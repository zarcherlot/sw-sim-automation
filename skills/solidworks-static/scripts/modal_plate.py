"""Project uniform transverse pressure onto a verified, simply supported rectangular Mindlin Tri6 mesh."""
import hashlib
import io
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.sparse import coo_matrix, diags, kron
from scipy.sparse.linalg import LinearOperator, eigsh, splu

from modal_ccx import require, write
from modal_step_response import modal_projection, positive_integer
from steady_shell_thermal import exterior_edges, load_mesh
from triangle_shape import shape


CHANNELS = ("UZ_mm", "SX_zplus_MPa", "SY_zplus_MPa", "SX_zminus_MPa", "SY_zminus_MPa")
TRI6_BARY = np.array(((1, 0, 0), (0, 1, 0), (0, 0, 1),
                      (.5, .5, 0), (0, .5, .5), (.5, 0, .5)))


def pinned_bytes(directory, record):
    path = (directory / record["path"]).resolve()
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == record["sha256"].lower(), f"Fingerprint differs for {path}")
    return data


def saved_global_z_pressure(entry):
    p = entry["parameters"]
    if p.get("pressure_type") == "swsPressureTypeNormal":
        entities = entry.get("sel", entry.get("selected", []))
        directions = [entity.get("geometry", {}).get("normal") for entity in entities]
        require(directions and all(direction is not None for direction in directions),
                "Saved normal pressure needs the oriented plane of every loaded face.")
        vectors = -np.asarray(directions, dtype=float)
    else:
        reference = entry.get("reference") or {}
        require(p.get("pressure_type") == "swsPressureTypeUseReferenceGeometry"
                and reference.get("feature_type") == "RefPlane"
                and p.get("direction_type") in (1, 2, 3), "Saved pressure direction is unavailable.")
        basis = np.asarray(reference.get("plane_transform"), dtype=float)
        require(basis.ndim == 1 and basis.size >= 13 and np.isfinite(basis).all() and abs(basis[12]-1) < 1e-9,
                "Invalid saved pressure reference frame.")
        vectors = basis[:9].reshape(3, 3)[[p["direction_type"]-1]]
    require(vectors.ndim == 2 and vectors.shape[1] == 3 and np.isfinite(vectors).all()
            and np.allclose(vectors, vectors[0], rtol=0, atol=1e-8)
            and np.allclose(abs(vectors[0]), [0,0,1], rtol=0, atol=1e-8),
            "Expected consistent saved pressure normal to global XY.")
    unit = p.get("unit_code")
    to_pa = {0: 1., 1: 6894.757293168, 2: 98066.5, 3: 1e6}
    require(type(unit) is int and unit in to_pa and np.isfinite(p["value"]),
            "Expected a finite saved pressure in a known unit.")
    return float(vectors[0,2] * p["value"] * to_pa[unit] * (-1 if p["reverse_direction"] else 1))


def restraint_sets(mesh, raw, names, tolerance, pressure_pa):
    xyz = mesh.xyz
    require(np.ptp(xyz[:, 2]) <= tolerance and mesh.nodes.shape[1] == 6, "Expected a flat global-XY Tri6 mesh.")
    lo, hi = xyz[:, :2].min(axis=0), xyz[:, :2].max(axis=0)
    require(np.all(hi-lo > 2*tolerance), "Plate dimensions are smaller than the coordinate tolerance.")
    along_x = (xyz[:, 0] <= lo[0]+tolerance) | (xyz[:, 0] >= hi[0]-tolerance)
    along_y = (xyz[:, 1] <= lo[1]+tolerance) | (xyz[:, 1] >= hi[1]-tolerance)
    exterior = {i for edge in exterior_edges(mesh) for i in edge.node_rows(mesh)}
    require(exterior == set(np.flatnonzero(along_x | along_y)), "Free edges do not match the rectangular perimeter.")
    expected = {"rx_on_x_edges": mesh.ids[along_x], "ry_on_y_edges": mesh.ids[along_y],
                "uz_perimeter": mesh.ids[along_x | along_y], "ux_uy_rz_full": mesh.ids, "pressure_full": mesh.ids}
    require(set(names) == set(expected) and len(set(names.values())) == len(names), "Each physical selection needs its own mapping.")
    data = json.loads(raw)
    records = data["boundaries"] if isinstance(data, dict) else data
    records = [entry for entry in records if entry.get("State", entry.get("state", 0)) == 0]
    selections = {entry["Name"]: entry for entry in records}
    require(len(records) == len(selections) and set(selections)==set(names.values()),
            "Active selection names differ from the declared plate load and restraints.")
    for role, ids in expected.items():
        entry = selections[names[role]]
        entities = entry["sel"] if "sel" in entry else entry["selected"]
        node_lists = [entity.get("ids", entity.get("nodes")) for entity in entities]
        require(node_lists and all(isinstance(nodes, list) and nodes for nodes in node_lists),
                f"Unresolved native node selection for {role}.")
        selected = {node for nodes in node_lists for node in nodes}
        require(selected == set(ids), f"Native selected nodes differ for {role}.")
        p = entry.get("parameters")
        require(isinstance(p, dict) and not entry.get("detail_error"),
                f"Missing native boundary definition for {role}.")
        if role == "pressure_full":
            require(entry.get("Type", entry.get("type_code")) == 1 and p.get("kind") == "pressure"
                    and p.get("nonuniform") is False and type(p.get("reverse_direction")) is bool
                    and math.isclose(saved_global_z_pressure(entry),pressure_pa,rel_tol=1e-8,abs_tol=1e-8),
                    "Saved full-face pressure differs from the declared uniform signed Z pressure.")
        else:
            masks = {"rx_on_x_edges": [False,False,False,True,False,False],
                     "ry_on_y_edges": [False,False,False,False,True,False],
                     "uz_perimeter": [False,False,True,False,False,False],
                     "ux_uy_rz_full": [True,True,False,False,False,True]}
            reference = entry.get("reference") or {}
            transform = reference.get("plane_transform")
            aligned = (reference.get("kind") in (None,"none","null") and not reference.get("feature_type")
                       or transform is not None and len(transform)>=13 and abs(transform[12]-1)<1e-9
                       and np.allclose(np.abs(np.asarray(transform[:9],dtype=float)),np.eye(3).ravel(),rtol=0,atol=1e-8))
            translation, rotation = p.get("translation_enabled", []), p.get("rotation_enabled", [])
            values = p.get("translation", []) + p.get("rotation", [])
            require(entry.get("Type", entry.get("type_code")) == 2 and p.get("kind") == "restraint"
                    and p.get("restraint_type") == "swsRestraintTypeReferenceGeometry"
                    and p.get("coordinate_type") == 1 and aligned and isinstance(translation, list)
                    and isinstance(rotation, list) and translation + rotation == masks[role]
                    and all(type(flag) is bool for flag in translation + rotation)
                    and len(values) == 6 and np.isfinite(values).all()
                    and all(abs(value) <= 1e-12 for flag,value in zip(masks[role],values) if flag),
                    f"Saved restraint axes, active degrees or prescribed values differ for {role}.")
    # Interleaved degrees of freedom are w, beta_x = Ry, beta_y = -Rx.
    free = np.column_stack((~(along_x | along_y), ~along_y, ~along_x)).ravel()
    return free, (hi-lo).prod()


def derivatives(xy, bary):
    n, dn = shape(np.asarray(bary), 6)
    jac = xy.transpose(0, 2, 1) @ dn
    det = np.linalg.det(jac)
    return n, dn @ np.linalg.inv(jac), det


def curvatures(g):
    b = np.zeros((len(g), 3, 18))
    b[:, 0, 1::3] = b[:, 2, 2::3] = g[:, :, 0]
    b[:, 1, 2::3] = b[:, 2, 1::3] = g[:, :, 1]
    return b


def plate_operators(mesh, plate):
    h, young, nu, density, ks, pressure = (float(plate[k]) for k in
        ("thickness_m", "young_Pa", "poisson", "density_kg_m3", "shear_factor", "pressure_global_z_Pa"))
    require(np.isfinite([h, young, nu, density, ks, pressure]).all() and min(h, young, density, ks)>0
            and -1<nu<.5 and pressure!=0, "Invalid isotropic plate properties or pressure.")
    elastic = young/(1-nu**2)*np.array(((1,nu,0),(nu,1,0),(0,0,(1-nu)/2)))
    bend = h**3/12*elastic
    shear = ks*h*young/(2*(1+nu))
    xy = mesh.xyz[mesh.nodes, :2]
    winding = np.sign((xy[:,1,0]-xy[:,0,0])*(xy[:,2,1]-xy[:,0,1])-(xy[:,1,1]-xy[:,0,1])*(xy[:,2,0]-xy[:,0,0]))
    points = [((1/3,1/3,1/3), .225)]
    for a,b,wt in ((.059715871789770,.470142064105115,.132394152788506),
                   (.797426985353087,.101286507323456,.125939180544827)):
        points.extend((bary,wt) for bary in ((a,b,b),(b,a,b),(b,b,a)))
    area = np.zeros(len(xy))
    stiffness = np.zeros((len(xy),18,18))
    scalar_mass = np.zeros((len(xy),6,6))
    element_force = np.zeros((len(xy),6))
    for bary, wt in points:
        n,g,det = derivatives(xy,bary)
        require(np.all(winding*det>0), "Folded plate element.")
        weight = abs(det)*wt/2
        b = curvatures(g)
        s = np.zeros((len(xy),2,18))
        s[:,0,::3],s[:,1,::3] = g[:,:,0],g[:,:,1]
        s[:,0,1::3] = s[:,1,2::3] = n
        stiffness += weight[:,None,None]*(b.transpose(0,2,1)@bend@b + shear*(s.transpose(0,2,1)@s))
        scalar_mass += weight[:,None,None]*np.outer(n,n)
        element_force += pressure*weight[:,None]*n
        area += weight

    def scatter(data, dofs, size):
        rows = np.broadcast_to(dofs[:,:,None],data.shape).ravel()
        cols = np.broadcast_to(dofs[:,None,:],data.shape).ravel()
        return coo_matrix((data.ravel(),(rows,cols)),shape=(size,size)).tocsr()

    count = len(mesh.ids)
    dofs = (3*mesh.nodes[:,:,None]+np.arange(3)).reshape(-1,18)
    k = scatter(stiffness,dofs,3*count)
    m = kron(scatter(scalar_mass,mesh.nodes,count),diags([density*h,density*h**3/12,density*h**3/12],0),format="csr")
    f = np.zeros(3*count)
    np.add.at(f[::3],mesh.nodes.ravel(),element_force.ravel())
    return k,m,f,area,dofs,elastic


def navier_fundamental_check(mesh, plate, free, mass, first_omega, first_shape):
    """Compare the first FE mode with the (1,1) flexural wave of the same supported plate."""
    xy = mesh.xyz[:, :2]
    spans = np.ptp(xy, axis=0)
    wave = np.pi / spans
    k2 = wave @ wave
    h, young, nu, rho = (plate[key] for key in ("thickness_m", "young_Pa", "poisson", "density_kg_m3"))
    shear = plate["shear_factor"] * young * h / (2 * (1 + nu))
    bend = young * h**3 / (12 * (1 - nu**2))
    m, inertia = rho*h, rho*h**3/12
    # In mass-normalized coordinates w and the rotation parallel to the wave vector,
    # compute the low root from determinant / high root to avoid thin-limit cancellation.
    a = shear*k2 / m
    b = (shear + bend*k2) / inertia
    c = shear*np.sqrt(k2 / (m*inertia))
    high_root = (a + b + np.hypot(a - b, 2*c)) / 2
    omega = np.sqrt(shear*bend*k2**2 / (m*inertia*high_root))

    free_w = free[::3]
    mw = mass[::3, ::3][free_w][:, free_w]
    w = first_shape[np.flatnonzero(free) % 3 == 0]
    sine = np.sin((xy[free_w] - xy.min(axis=0))*wave).prod(axis=1)
    mass_w = mw @ w
    normalization = (w @ mass_w) * (sine @ (mw @ sine))
    mac = float(np.clip((sine @ mass_w)**2 / normalization, 0., 1.)) if normalization > 0 else None
    return {"spans_xy_m": spans.tolist(), "wave_numbers": [1, 1],
            "frequency_Hz": float(omega/(2*np.pi)), "first_FE_frequency_Hz": float(first_omega/(2*np.pi)),
            "first_FE_relative_frequency_difference": float(first_omega/omega - 1), "transverse_mass_MAC": mac}


def probe_operator(mesh, probe_id, dofs, area, elastic, h):
    match = np.flatnonzero(mesh.ids == probe_id)
    require(len(match)==1, "Probe is not a mesh node.")
    node = match.item()
    elems,slots = np.where(mesh.nodes==node)
    weights = area[elems]/area[elems].sum()
    op = np.zeros((5, 3*len(mesh.ids)))
    op[0,3*node]=1000
    for e,slot,w in zip(elems,slots,weights):
        _,g,_ = derivatives(mesh.xyz[mesh.nodes[[e]],:2],TRI6_BARY[slot])
        op[1:3,dofs[e]] += w*h/2e6*(elastic@curvatures(g)[0])[:2]
    op[3:5] = -op[1:3]
    return op,node,mesh.element_ids[elems]


def native_layers(directory, records, mesh, op, probe_id):
    def table(key,headers):
        raw = pinned_bytes(directory,records[key])
        header = raw.splitlines()[0].decode("utf-8-sig").strip()
        require(header in headers, f"Unexpected native columns for {key}.")
        t = np.loadtxt(io.BytesIO(raw),delimiter=",",skiprows=1,ndmin=2)
        require(t.shape[1] == len(header.split(",")) and np.isfinite(t).all() and
                np.all(t[:,0]==t[:,0].astype(np.int64)) and np.isin(t[:,0],mesh.ids).all(),
                f"Invalid native table {key}.")
        return t
    unit = records["rotation_unit"]
    require(unit in ("rad","deg"), "Declare the angular unit from the executed API call.")
    headers = [f"id,rx_{u},ry_{u},rz_{u}" for u in ("rad","deg")]
    rotation = table("rotations",headers + [h + ",rres_" + h[-3:] for h in headers])
    order = np.argsort(rotation[:,0])
    sorted_ids = rotation[order,0]
    require(np.array_equal(sorted_ids,np.sort(mesh.ids)), "Native rotations must cover each mesh node once.")
    rx,ry = rotation[order[np.searchsorted(sorted_ids,mesh.ids)],1:3].T
    if unit=="deg":
        rx,ry = np.deg2rad(rx),np.deg2rad(ry)
    bending = op[1:3]@np.column_stack((np.zeros(len(rx)),ry,-rx)).ravel()
    def side_value(key):
        t = table(key,["id,stress_MPa"])
        v = t[t[:,0]==probe_id,1]
        require(len(v) and np.all(v==v[0]), f"Missing or conflicting selected-node stresses in {key}.")
        return float(v[0])
    top,bottom = (np.array([side_value(s+"_sx"),side_value(s+"_sy")]) for s in ("top","bottom"))
    atol,rtol = records["match_atol_MPa"],records["match_rtol"]
    require(np.isfinite([atol,rtol]).all() and min(atol,rtol)>=0, "Invalid recovery comparison tolerances.")
    half = (top-bottom)/2
    matches = [s for s,v in (("Top",half),("Bottom",-half)) if np.allclose(v,bending,rtol=rtol,atol=atol)]
    return {"probe_node_id":int(probe_id),"native_rotation_unit":unit,"top_SX_SY_MPa":top.tolist(),
            "bottom_SX_SY_MPa":bottom.tolist(),"membrane_half_sum_MPa":((top+bottom)/2).tolist(),
            "top_minus_bottom_half_difference_MPa":half.tolist(),"recovered_zplus_bending_SX_SY_MPa":bending.tolist(),
            "test_tolerances":{"atol_MPa":atol,"rtol":rtol},"matching_selectors":matches,
            "native_selector_for_positive_z":matches[0] if len(matches)==1 else None}


def run_plate(card_path, output):
    card_path,output = Path(card_path),Path(output)
    require(not output.exists(),"Choose a new output directory.")
    raw = card_path.read_bytes()
    card = json.loads(raw.decode("utf-8-sig"))
    directory = card_path.parent
    files = card["mesh"]
    receipt = json.loads(pinned_bytes(directory,files["receipt"]))
    require(all(files[key]["sha256"].lower()==receipt[key+"_sha256"].lower() for key in ("nodes","elements")),
            "Mesh tables do not match the reopened mesh receipt.")
    tol = float(card["geometry_tolerance_m"])
    require(np.isfinite(tol) and tol>0, "Invalid geometric tolerance.")
    mesh = load_mesh(pinned_bytes(directory,files["nodes"]),pinned_bytes(directory,files["elements"]),tol)
    require((len(mesh.ids),len(mesh.nodes),mesh.nodes.shape[1])==(receipt["nodes"],receipt["elements"],6)
            and receipt["element_slots"]==6, "Reopened Tri6 counts differ.")
    p = card["plate"]
    selections = pinned_bytes(directory,files["selections"])
    free,expected_area = restraint_sets(mesh,selections,card["selection_names"],tol,p["pressure_global_z_Pa"])
    response = card["response"]
    require("modes" not in response and "channels" not in response, "Supply response settings without a precomputed basis.")
    binding = json.loads(pinned_bytes(directory,files["binding"]))
    require(binding["study"]==response["study_id"] and binding["ConfigurationName"]==card["configuration"],
            "CWR binding and requested study/configuration differ.")
    if binding.get("schema") == "saved-plate-boundary/1":
        require(binding["mesh"]==receipt and binding["selections_sha256"]==hashlib.sha256(selections).hexdigest(),
                "Reopened plate mesh and boundary selections must come from the same binding.")
    saved = binding.get("saved_plate")
    require(isinstance(saved,dict) and saved.get("centered") is True and saved.get("homogeneous_isotropic") is True
            and saved.get("shell_count")==1 and saved.get("contact_sets")==0 and saved.get("component_contact_overrides")==0
            and all(math.isclose(saved[key],p[key],rel_tol=1e-8,abs_tol=1e-12)
                    for key in ("young_Pa","poisson","density_kg_m3","thickness_m")),
            "Bind one centered homogeneous isotropic shell and its saved properties and contact inventory.")
    k,m,f,area,dofs,elastic = plate_operators(mesh,p)
    require(np.isclose(area.sum(),expected_area,rtol=1e-7,atol=tol**2) and
            np.isclose(f.sum()/p["pressure_global_z_Pa"],expected_area,rtol=1e-7,atol=tol**2),
            "Plate area or integrated pressure mismatch.")
    op,node,patch = probe_operator(mesh,card["probe_node_id"],dofs,area,elastic,p["thickness_m"])
    n = positive_integer(response["retained_modes"],"Retained modal count")+1
    require(n<free.sum(), "Mesh has too few free DOFs for a mode beyond the cutoff.")
    kf,mf = k[free][:,free].tocsc(),m[free][:,free].tocsr()
    lu = splu(kf)
    state = np.zeros(len(f))
    state[free] = lu.solve(f[free])
    reaction = k@state-f
    residual = np.linalg.norm(reaction[free])/np.linalg.norm(f)
    relative_balance = abs(reaction[::3].sum()+f.sum())/abs(f.sum())
    require(residual<1e-6 and relative_balance<1e-6, "Independent static solve or reaction balance failed.")
    lam,phi = eigsh(kf,k=n,M=mf,sigma=0,which="LM",tol=1e-11,
                    v0=np.random.default_rng(48156).standard_normal(kf.shape[0]),
                    OPinv=LinearOperator(kf.shape,matvec=lu.solve))
    order = np.argsort(lam)
    lam,phi = lam[order],phi[:,order]
    require(np.all(lam>0), "Expected positive natural frequencies.")
    inertial = mf@phi
    eig_res = np.linalg.norm(kf@phi-inertial*lam,axis=0)/np.linalg.norm(inertial*lam,axis=0)
    orth = float(np.max(abs(phi.T@inertial-np.eye(n))))
    require(eig_res.max()<1e-6 and orth<1e-6, "Eigenpairs or mass normalization failed.")
    force = f[free]@phi
    shape_values = op[:,free]@phi
    contributions = shape_values*(force/lam)
    modes = [{"rank":i+1,"omega_rad_s":float(np.sqrt(v)),"frequency_Hz":float(np.sqrt(v)/(2*np.pi)),
              "generalized_force":float(force[i]),"mass_normalized_probe_readouts":shape_values[:,i].tolist(),
              "static_contribution":contributions[:,i].tolist()} for i,v in enumerate(lam)]
    projection = dict(response,modes=modes,channels=[{"key":k,"unit":"mm" if k=="UZ_mm" else "MPa"} for k in CHANNELS])
    modal_projection(projection,"time_s")
    check = {"method":"independent global-XY rectangular Reissner-Mindlin Tri6", "study_binding":binding,
             "card_sha256":hashlib.sha256(raw).hexdigest(),"input_mesh_files":files,"plate":p,
             "pressure_resultant_global_z_N":float(f.sum()),"area_m2":float(area.sum()),
             "translational_mass_kg_per_m2":p["density_kg_m3"]*p["thickness_m"],
             "rotary_inertia_kg":p["density_kg_m3"]*p["thickness_m"]**3/12,
             "probe_xyz_m":mesh.xyz[node].tolist(),"probe_patch_element_ids":patch.tolist(),
             "fiber_global_z_m":[float(mesh.xyz[node,2]+s*p["thickness_m"]/2) for s in (1,-1)],
             "static":dict(zip(CHANNELS,(op@state).tolist())),"static_reaction_global_z_N":float(reaction[::3].sum()),
             "static_free_residual_fraction":float(residual),"force_closure_fraction":float(relative_balance),
             "max_eigen_residual":float(eig_res.max()),"max_mass_orthogonality_error":orth,
             "cutoff_relative_gap":float(np.sqrt(lam[-1]/lam[-2])-1),
             "navier_fundamental":navier_fundamental_check(mesh,p,free,m,np.sqrt(lam[0]),phi[:,0])}
    if "native_layers" in card:
        layer_card = card["native_layers"]
        static_mesh = json.loads(pinned_bytes(directory,layer_card["mesh_receipt"]))
        require(all(static_mesh[key] == receipt[key] for key in ("nodes_sha256","elements_sha256")),
                "Static layer fields must use the same node coordinates and connectivity.")
        check["native_layers"] = native_layers(directory,layer_card,mesh,op,card["probe_node_id"])
    output.parent.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(dir=output.parent,prefix=".plate-") as tmp:
        export = Path(tmp)/"export"
        export.mkdir()
        (export/"input.json").write_bytes(raw)
        write(export/"projection.json",projection)
        write(export/"plate-checks.json",check)
        export.rename(output)
    return output/"projection.json"
