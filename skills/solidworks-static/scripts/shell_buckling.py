"""Recompute doubly symmetric in-plane buckling on a reopened SOLIDWORKS shell mesh."""
import argparse
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.sparse import coo_matrix, eye, kron
from scipy.sparse.linalg import LinearOperator, eigsh, splu

from ccx_static_evidence import FORCE_TO_N
from modal_ccx import digest, ordered_elements, read, require, write
from modal_prestress import pinned
from triangle_shape import EDGES, GRAD_BARY, shape


FORCE_UNITS = {"swsForceUnitNOrNm": FORCE_TO_N["N"], "swsForceUnitlbOrlbin": FORCE_TO_N["lbf"]}
LENGTH_TO_M = {0: 0.001, 1: 0.01, 2: 1., 3: 0.0254, 4: 0.3048}
GEOMETRY_TOL_M = 3e-7
# Degree-four quadrature on the reference triangle. The weights sum to 1/2.
QUADRATURE = [
    (np.roll([a, a, 1-2*a], i), weight)
    for a, weight in ((0.445948490915965, 0.111690794839005),
                      (0.091576213509771, 0.054975871827661))
    for i in range(3)
]


def pinned_file(directory, filename, expected):
    path = (directory / filename).resolve()
    require(path.is_relative_to(directory.resolve()) and digest(path) == expected.lower(),
            f"Fingerprint or location differs for {filename}.")
    return path


def archive(export_file, export_sha, reopen_file, reopen_sha):
    export = pinned(export_file.parent, export_file.name, export_sha)
    reopen = pinned(reopen_file.parent, reopen_file.name, reopen_sha)
    require(export["schema"] == "saved-shell-buckling-export/1"
            and reopen["schema"] == "saved-shell-buckling-reopen/1"
            and export["native_solver_invoked"] is False and reopen["native_results_present"] is False,
            "Expected a native mesh-only buckling export and its reopened receipt.")
    for name in ("study", "configuration", "model_sha256", "cwr_sha256", "mesh"):
        require(export[name] == reopen[name], f"Live and reopened {name} differ.")
    for label in ("model", "cwr"):
        saved = pinned_file(export_file.parent, export[label], export[label+"_sha256"])
        require(saved == Path(reopen[label]).resolve(), f"Reopen points to a different {label}.")
    definition = pinned(export_file.parent, "definition.json", export["definition_sha256"])
    require((definition["study"], definition["configuration"]) == (reopen["study"], reopen["configuration"])
            and definition["analysis_type"] == 2 and definition["mesh_type"] in (1, 2),
            "The saved definition is not the reopened shell buckling study.")
    for table in ("nodes", "elements"):
        pinned_file(export_file.parent,f"mesh-live/{table}.csv",export["mesh"][table+"_sha256"])
    return definition, reopen["mesh"], export["source_sha256"]


def thin_section(definition):
    options = definition["options"]
    require(options["UseSoftSpring2"] is False and options["CheckFlowPressure2"] is False
            and options["ThermalResults"] == 0, "Soft springs and imported prestress require their own transfer.")
    material, = definition["materials"]
    require(not definition["solid_geometry"] and material["kind"] == "shell"
            and material["State"] == material["Formulation"] == material["ShellOffsetOption"] == 0
            and material["ShellOffsetValue"] == 0 and material["ShellUnit"] in LENGTH_TO_M,
            "Expected one active centered thin shell and no solids.")
    face, = material["entities"]
    require(face["kind"] == "face", "Expected a shell face.")
    props = material["material"]["properties_SI"]
    require(material["material"]["model_type"] == 0 and
            not any(props[key]["temperature_curve"] for key in ("EX","NUXY")),
            "The saved shell must be temperature-independent and linearly isotropic.")
    e, nu = props["EX"]["value"], props["NUXY"]["value"]
    thickness = material["ShellThickness"]*LENGTH_TO_M[material["ShellUnit"]]
    require(np.isfinite([e,nu,thickness]).all() and e > 0 and -1 < nu < .5 and thickness > 0,
            "Invalid shell elastic values or thickness.")
    return face, e, nu, thickness


def section(definition):
    face, e, nu, thickness = thin_section(definition)
    require(face["surface"] == "plane" and np.allclose(np.abs(face["normal"]), [0,0,1], atol=1e-8, rtol=0),
            "Expected a single plane parallel to global XY.")
    return face, e, nu, thickness


def read_triangles(directory, receipt, family):
    node_path = pinned_file(directory,"nodes.csv",receipt["nodes_sha256"])
    element_path = pinned_file(directory,"elements.csv",receipt["elements_sha256"])
    nodes = np.loadtxt(node_path,delimiter=",",skiprows=1,ndmin=2)
    raw = np.loadtxt(element_path,delimiter=",",skiprows=1,dtype=np.int64,ndmin=2)
    ids = nodes[:,0].astype(np.int64)
    slots = raw.shape[1]-1
    require(nodes.shape == (receipt["nodes"],4) and len(raw) == receipt["elements"]
            and slots == receipt["element_slots"] and slots in (3,6)
            and np.isfinite(nodes).all() and np.array_equal(ids,nodes[:,0]) and np.all(ids>0)
            and np.all(np.diff(ids)>0) and len(set(raw[:,0]))==len(raw),
            "Native triangle counts, IDs or interpolation differ.")
    xyz = nodes[:,1:]
    ordered = ordered_elements(dict(zip(ids,xyz)),raw,family,slots==6)
    require({node for _,row in ordered for node in row} == set(ids),"Native mesh contains unused nodes.")
    return ids, xyz, ordered, slots


class TriangleMesh:
    def __init__(self, directory, receipt):
        self.ids, self.xyz, ordered, self.slots = read_triangles(directory,receipt,"membrane")
        self.xy = self.xyz[:,:2]
        self.count = len(ordered)
        ids = self.ids
        self.indices = np.searchsorted(ids,[row for _,row in ordered])
        self.triangles = self.xy[self.indices[:,:3]]
        self.jac = (self.triangles[:,1:]-self.triangles[:,:1]).transpose(0,2,1)
        self.det = np.linalg.det(self.jac)
        require(np.all(self.det>GEOMETRY_TOL_M**2),"Degenerate triangle in the shell.")
        self.inverse = np.linalg.inv(self.jac)
        self.dofs = (2*self.indices[:,:,None]+[0,1]).reshape(self.count,-1)
        self.midside_error = None
        if self.slots == 6:
            midpoints = self.triangles[:,EDGES].mean(axis=2)
            self.midside_error = float(np.linalg.norm(midpoints-self.xy[self.indices[:,3:]],axis=2).max())
            require(self.midside_error <= GEOMETRY_TOL_M,"Quadratic shell edges must be straight.")

    def matrix(self, local, selection, width, size):
        rows = np.repeat(selection,width,axis=1)
        cols = np.tile(selection,(1,width))
        values = (local+local.transpose(0,2,1))/2
        return coo_matrix((values.ravel(),(rows.ravel(),cols.ravel())),shape=(size,size)).tocsc()

    def sample(self, points, vectors):
        samples = []
        for point in points:
            rs = np.einsum("eij,ej->ei",self.inverse,point-self.triangles[:,0])
            bary = np.column_stack((1-rs.sum(axis=1),rs))
            owners = np.flatnonzero(np.min(bary,axis=1) >= -1e-7)
            require(owners.size > 0, f"No analysis triangle contains physical sample point {point.tolist()}.")
            index = owners[0]
            values,_ = shape(bary[index],self.slots)
            samples.append(values @ vectors[self.indices[index]])
        return np.array(samples)


def validate_face(mesh, face, quality):
    require(quality == (1 if mesh.slots == 6 else 0),"Saved mesh quality differs from its interpolation.")
    bounds = np.array([mesh.xyz.min(axis=0),mesh.xyz.max(axis=0)])
    require(np.allclose(bounds.ravel(),face["box_m"],atol=GEOMETRY_TOL_M,rtol=0)
            and np.ptp(mesh.xyz[:,2]) <= GEOMETRY_TOL_M
            and np.isclose(mesh.det.sum()/2,face["area_m2"],rtol=2e-6,atol=0),
            "Mesh plane, bounds or area differ from the selected CAD face.")


def selected(boundary, geometry_kind):
    item, = boundary["selected"]
    require(boundary["detail_error"] is None and item["node_error"] is None
            and item["geometry"]["kind"] == geometry_kind and item["nodes"],
            f"Missing {geometry_kind} support/load-node readback for {boundary['Name']}.")
    return item


@dataclass
class Symmetry:
    fixed: np.ndarray
    cuts: list
    load_index: int
    force: np.ndarray


def boundary_conditions(definition, face, mesh):
    active = [row for row in definition["boundaries"] if row["State"] == 0]
    constraints = [row for row in active if row["Type"] == 2]
    loads = [row for row in active if row["Type"] == 3]
    require(len(active) == 4 and len(constraints) == 3 and len(loads) == 1,
            "Expected a face restraint, two mirror cuts and one saved vertex force.")
    for row in active:
        reference = row["reference"]
        require(reference and reference["feature_type"] == "RefPlane"
                and np.allclose(reference["plane_transform"][:9],np.eye(3).ravel(),rtol=0,atol=1e-8),
                f"{row['Name']} does not use global XY reference axes.")
    cuts = {}
    face_count = 0
    for row in constraints:
        data = row["parameters"]
        require(data and data["coordinate_type"] == 1 and not any(data["translation"]) and not any(data["rotation"]),
                "Expected a homogeneous restraint in the checked reference plane.")
        translated = np.flatnonzero(data["translation_enabled"])
        require(translated.size == 1,"Each fixture must constrain exactly one translation.")
        translation_axis = int(translated[0])
        rotations = np.asarray(data["rotation_enabled"])
        if translation_axis == 2:
            item = selected(row,"face")
            require(data["restraint_type"] == "swsRestraintTypeFlatFace" and np.array_equal(rotations,[1,1,0])
                    and np.array_equal(sorted(item["nodes"]),mesh.ids)
                    and np.allclose(item["geometry"]["box_m"],face["box_m"],rtol=0,atol=GEOMETRY_TOL_M),
                    "The global UZ, RX and RY restraint must cover the analysis face.")
            face_count += 1
            continue
        item = selected(row,"edge")
        edge = item["geometry"]
        ends = np.asarray(edge["ends_m"])
        require(data["restraint_type"] == "swsRestraintTypeReferenceGeometry" and edge["circle"] is None
                and np.array_equal(rotations,np.arange(3) != translation_axis)
                and abs(ends[1,translation_axis]-ends[0,translation_axis]) <= GEOMETRY_TOL_M,
                "An in-plane fixture is not a straight mirror edge with matching rotation components.")
        axis = translation_axis
        coordinate = float(ends[:,axis].mean())
        other = 1-axis
        along = ends[:,other]
        mask = np.abs(mesh.xy[:,axis]-coordinate) <= GEOMETRY_TOL_M
        require(axis not in cuts and np.any(mask) and np.array_equal(sorted(item["nodes"]),mesh.ids[mask])
                and np.allclose([mesh.xy[mask,other].min(),mesh.xy[mask,other].max()],
                                [along.min(),along.max()],atol=GEOMETRY_TOL_M,rtol=0)
                and min(abs(coordinate-mesh.xy[:,axis].min()),abs(coordinate-mesh.xy[:,axis].max())) <= GEOMETRY_TOL_M,
                "Mirror edge does not bind all mesh nodes on the external cut.")
        cuts[axis] = (coordinate,mask,row["Name"])
    require(face_count == 1 and set(cuts) == {0,1}, "Both mirror cuts and the planar face restraint are required.")

    row, = loads
    coordinate_system, = definition["force_coordinate_systems"]
    data = row["parameters"]
    require(coordinate_system == {"Name":row["Name"],"custom_coordinate_system":False}
            and data and data["force_type"] == "swsForceTypeForceOrMoment" and data["unit"] in FORCE_UNITS
            and not data["nonuniform"] and not any(data["moments_enabled"]),
            "Expected one uniform Cartesian vertex force without an applied couple.")
    components = np.flatnonzero(data["components_enabled"])
    require(components.size == 1,"Expected one enabled force component.")
    force_axis = int(components[0])
    force = FORCE_UNITS[data["unit"]]*np.asarray(data["components"],dtype=float)
    require(force_axis in (0,1) and np.isfinite(force).all() and np.count_nonzero(force)==1
            and force[force_axis] != 0,"Expected one signed in-plane force component.")
    load = selected(row,"vertex")
    load_id, = load["nodes"]
    index = int(np.searchsorted(mesh.ids,load_id))
    load_xyz = np.asarray(load["geometry"]["xyz_m"])
    require(index < len(mesh.ids) and mesh.ids[index] == load_id
            and np.allclose(mesh.xyz[index],load_xyz,atol=GEOMETRY_TOL_M,rtol=0)
            and not any(cut[1][index] for cut in cuts.values())
            and force[force_axis]*(cuts[force_axis][0]-load_xyz[force_axis]) > 0,
            "Applied force must act at a single vertex away from the cuts, toward its mirror plane.")
    dofs = np.concatenate([2*np.flatnonzero(cuts[axis][1])+axis for axis in (0,1)])
    return Symmetry(dofs,[cuts[0],cuts[1]],index,force)


def strain_matrix(gradient):
    b = np.zeros((gradient.shape[0],3,2*gradient.shape[1]))
    b[:,0,::2] = b[:,2,1::2] = gradient[:,:,0]
    b[:,1,1::2] = b[:,2,::2] = gradient[:,:,1]
    return b


def stiffness(mesh, elasticity, thickness, u=None):
    geometric = u is not None
    width = mesh.slots if geometric else 2*mesh.slots
    local = np.zeros((mesh.count,width,width))
    for bary, weight in QUADRATURE:
        _, gradient = shape(bary,mesh.slots)
        g = gradient @ mesh.inverse
        b = strain_matrix(g)
        if geometric:
            stress = np.einsum("eij,ej->ei",b,u[mesh.dofs]) @ elasticity.T
            tensor = np.stack((stress[:,0],stress[:,2],stress[:,2],stress[:,1]),axis=1).reshape(-1,2,2)
            contribution = g @ tensor @ g.transpose(0,2,1)
        else:
            contribution = b.transpose(0,2,1) @ elasticity @ b
        local += (thickness*weight*mesh.det)[:,None,None] * contribution
    if geometric:
        return kron(mesh.matrix(local,mesh.indices,width,len(mesh.ids)),eye(2),format="csc")
    return mesh.matrix(local,mesh.dofs,width,2*len(mesh.ids))


def spectrum(k, kg, lu, modes, direction):
    solver = LinearOperator(k.shape,matvec=lu.solve,dtype=float)
    mu, vectors = eigsh(-kg,M=k,Minv=solver,k=modes,which=direction,tol=1e-10,
                        v0=np.random.default_rng(251).standard_normal(k.shape[0]))
    indices = np.flatnonzero(mu>0 if direction=="LA" else mu<0)
    indices = indices[np.argsort(np.abs(mu[indices]))[::-1]]
    return 1/mu[indices],vectors[:,indices]


def solve(export_file, export_sha, reopen_file, reopen_sha, output, mode_count=4):
    definition, receipt, source_sha = archive(export_file,export_sha,reopen_file,reopen_sha)
    mesh = TriangleMesh(reopen_file.parent/"mesh-reopened",receipt)
    face, young, nu, thickness = section(definition)
    validate_face(mesh,face,definition["mesh_quality"])
    symmetry = boundary_conditions(definition,face,mesh)
    force = np.zeros_like(mesh.xy)
    force[symmetry.load_index] = symmetry.force[:2]
    force = force.ravel()
    free = np.setdiff1d(np.arange(force.size),symmetry.fixed)
    require(0 < mode_count < len(free),"Mode count must be smaller than the free DOF count.")
    d = young/(1-nu**2)*np.array([[1,nu,0],[nu,1,0],[0,0,(1-nu)/2]])
    elastic = stiffness(mesh,d,thickness)
    k = elastic[free,:][:,free]
    lu = splu(k)
    preload = np.zeros_like(force)
    preload[free] = lu.solve(force[free])
    reactions = (elastic@preload-force).reshape(-1,2)
    geo = stiffness(mesh,d,thickness,preload)[free,:][:,free]
    positive, pos_vectors = spectrum(k,geo,lu,mode_count,"LA")
    negative, neg_vectors = spectrum(k,geo,lu,mode_count,"SA")
    require(positive.size > 0,"No positive in-plane buckling factor found.")
    factors = np.r_[positive,negative]
    vectors = np.column_stack((pos_vectors,neg_vectors))
    elastic_action = k@vectors
    geometric_action = (geo@vectors)*factors
    residual = np.linalg.norm(elastic_action+geometric_action,axis=0)/(
        np.linalg.norm(elastic_action,axis=0)+np.linalg.norm(geometric_action,axis=0))
    require(np.max(residual) < 1e-5 and float(vectors[:,0] @ (geo @ vectors[:,0])) < 0,
            "Initial-stress eigenproblem failed its residual or compressive-work check.")

    ref = float(np.linalg.norm(symmetry.force))
    static = reactions + force.reshape(-1,2)
    force_error = static.sum(axis=0)
    moment_error = float(np.sum(mesh.xy[:,0]*static[:,1]-mesh.xy[:,1]*static[:,0]))
    cut_reactions = [reactions[cut[1]].sum(axis=0) for cut in symmetry.cuts]
    require(np.linalg.norm(force_error) < 1e-6*ref
            and abs(moment_error) < 1e-6*ref*np.linalg.norm(np.ptp(mesh.xy,axis=0))
            and float(symmetry.force[:2] @ preload.reshape(-1,2)[symmetry.load_index]) > 0,
            "The signed preload failed its displacement or equilibrium checks.")
    u2 = np.zeros_like(force)
    u2[free] = lu.solve(2*force[free])
    geo2 = stiffness(mesh,d,thickness,u2)[free,:][:,free]
    factors2,_ = spectrum(k,geo2,lu,1,"LA")
    require(factors2.size == 1 and abs(2*factors2[0]/positive[0]-1) < 1e-7,
            "Doubling the signed load did not halve the first positive factor.")

    output.mkdir(parents=True,exist_ok=False)
    mode = np.zeros((force.size,factors.size))
    mode[free] = vectors
    mode = mode.reshape(-1,2,factors.size)
    mode /= np.max(np.linalg.norm(mode,axis=1),axis=0)
    np.savez_compressed(output/"modes.npz",ids=mesh.ids,factors=factors,ux_uy=mode)
    np.savetxt(output/"preload.csv",np.column_stack((mesh.ids,mesh.xyz,preload.reshape(-1,2),reactions)),
               fmt=["%d"]+["%.14g"]*7,header="id,x_m,y_m,z_m,ux_m,uy_m,rx_N,ry_N",comments="",delimiter=",")
    physical = positive[0]*ref
    result = {
        "schema":"plane-shell-buckling/1","study":definition["study"],"configuration":definition["configuration"],
        "method":"Affine Tri3/Tri6 plane stress initial-stress stiffness on a reopened SOLIDWORKS CWR mesh",
        "export":str(export_file.resolve()),"export_sha256":export_sha.lower(),"source_model_sha256":source_sha,
        "reopen":str(reopen_file.resolve()),"reopen_sha256":reopen_sha.lower(),"mesh":receipt,
        "midside_coordinate_error_m":mesh.midside_error,"E_Pa":young,"nu":nu,"thickness_m":thickness,
        "cuts":[{"axis":axis,"coordinate_m":cut[0],"name":cut[2],"nodes":int(cut[1].sum()),
                 "reaction_xy_N":cut_reactions[axis].tolist()} for axis,cut in enumerate(symmetry.cuts)],
        "parity":{"x_cut":["odd","even"],"y_cut":["even","odd"]},"out_of_plane":"face UZ, RX, RY constrained",
        "load_node":int(mesh.ids[symmetry.load_index]),"load_vertex_xyz_m":mesh.xyz[symmetry.load_index].tolist(),
        "reference_force_N":symmetry.force.tolist(),"force_residual_xy_N":force_error.tolist(),
        "moment_residual_Nm":moment_error,"reference_force_scale_check":2.0,
        "scaled_first_factor":float(factors2[0]),"scaled_critical_force_N":float(2*ref*factors2[0]),
        "spectrum":[{"factor":float(factor),"relative_eigen_residual":float(error)}
                    for factor,error in zip(factors,residual)],
        "first_positive_factor":float(positive[0]),"critical_single_vertex_N":float(physical),
        "critical_single_vertex_lbf":float(physical/FORCE_TO_N["lbf"]),
        "mode_vectors_sha256":digest(output/"modes.npz"),"preload_sha256":digest(output/"preload.csv")
    }
    write(output/"result.json",result)
    return result


def sample_solution(result_path, points):
    result = read(result_path)
    require(result["schema"] == "plane-shell-buckling/1","Expected a planar buckling result.")
    mesh = TriangleMesh(Path(result["reopen"]).parent/"mesh-reopened",result["mesh"])
    with np.load(pinned_file(result_path.parent,"modes.npz",result["mode_vectors_sha256"])) as data:
        require(np.array_equal(data["ids"],mesh.ids) and data["factors"][0] == result["first_positive_factor"],
                "Mode-vector node IDs or mode number differ from the recorded solution.")
        return result,mesh.sample(points,data["ux_uy"][:,:,0])


def compare(left, right, points_path):
    points = np.loadtxt(points_path,delimiter=",",skiprows=1,ndmin=2)
    require(points.shape[1] == 2 and len(points) > 1 and np.isfinite(points).all(),
            "Provide distinct shared sample points in x_m,y_m.")
    require(np.unique(points,axis=0).shape[0] == len(points),"Sample points must not repeat.")
    a, va = sample_solution(left,points)
    b, vb = sample_solution(right,points)
    require(all(a[key] == b[key] for key in
                ("source_model_sha256","configuration","E_Pa","nu","thickness_m","parity"))
            and np.allclose([cut["coordinate_m"] for cut in a["cuts"]],
                            [cut["coordinate_m"] for cut in b["cuts"]],atol=GEOMETRY_TOL_M,rtol=0)
            and np.allclose(a["reference_force_N"],b["reference_force_N"])
            and np.allclose(a["load_vertex_xyz_m"],b["load_vertex_xyz_m"],atol=GEOMETRY_TOL_M,rtol=0),
            "The modes use different source geometry, material, symmetry or loading.")
    norms = float(np.linalg.norm(va)*np.linalg.norm(vb))
    require(norms > 0,"Shared sample points do not resolve movement of both modes.")
    correlation = float(np.sum(va*vb))/norms
    return {"left_study":a["study"],"right_study":b["study"],"samples":len(points),
            "points_sha256":digest(points_path),"sampled_vector_MAC":min(1.,correlation**2),
            "relative_load_change_using_right":abs(a["first_positive_factor"]/b["first_positive_factor"]-1)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action",required=True)
    run = commands.add_parser("solve")
    run.add_argument("export",type=Path)
    run.add_argument("reopen",type=Path)
    run.add_argument("output",type=Path)
    run.add_argument("--export-sha256",required=True)
    run.add_argument("--reopen-sha256",required=True)
    run.add_argument("--modes",type=int,default=4)
    matching = commands.add_parser("compare")
    for name in ("left","right","points","output"):
        matching.add_argument(name,type=Path)
    args = parser.parse_args()
    if args.action == "solve":
        response = solve(args.export,args.export_sha256,args.reopen,args.reopen_sha256,args.output,args.modes)
        print(f"{response['study']}: factor {response['first_positive_factor']:.10g}, "
              f"one vertex {response['critical_single_vertex_N']:.10g} N")
    else:
        require(not args.output.exists(),"Choose a new mode-comparison output file.")
        response = compare(args.left,args.right,args.points)
        write(args.output,response)
        print(f"Sampled vector MAC {response['sampled_vector_MAC']:.10g} "
              f"for {response['samples']} points")


if __name__ == "__main__":
    main()
