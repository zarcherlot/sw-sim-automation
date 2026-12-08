"""Recompute prestressed modes on a reopened planar SOLIDWORKS Tri6 thin shell."""

import argparse
from dataclasses import dataclass
import csv
import math
from pathlib import Path

import numpy as np

from ccx_static_evidence import FORCE_TO_N, number
from modal_ccx import (
    check_frd_geometry, digest, fixture_dofs, load_mesh, ordered_elements,
    parse_spectrum, read, read_ascii_frd_fields, require, section, write,
)
from modal_ccx_prestress import run_deck
from modal_prestress import pinned, straight_edge


PRESSURE_TO_PA = {
    "swsStrengthUnitPSI": FORCE_TO_N["lbf"] / 0.0254**2,
    "swsStrengthUnitPascal": 1.,
    "swsStrengthUnitNewtonPerSquareMillimeter": 1.e6,
}
TRI_EDGES = ((0,1),(1,2),(2,0))
LINE_WEIGHTS = np.array([1/6, 1/6, 2/3])


@dataclass
class ShellModel:
    ids: list
    xyz: np.ndarray
    elements: list
    areas: np.ndarray
    thickness: float
    young: float
    poisson: float
    density: float
    fixed: dict
    load: np.ndarray
    proof: dict


def physical_readback(value):
    if isinstance(value,dict):
        return {k:physical_readback(v) for k,v in value.items() if k!="persist_ref"}
    if isinstance(value,list):
        return [physical_readback(v) for v in value]
    return value


def shell_archive(native, receipt_sha256, definition_sha256):
    receipt = pinned(native,"modal-run.json",receipt_sha256)
    archive = receipt.get("shell_prestress")
    archive_options = None
    if archive:
        live = pinned(native,"definition.json",archive["live_definition_sha256"])
        filename, expected = "definition-reopened-shell.json",archive["reopened_definition_sha256"]
        definition = pinned(native,filename,expected)
        require(physical_readback(live) == physical_readback(definition),"Live and reopened shell definitions differ.")
        for stage in ("live","reopened"):
            pinned(native,f"mesh-{stage}/elements-native.csv",archive[f"full_{stage}_elements_sha256"])
        options = receipt["shell_options"]
        archive_options = pinned(native,"shell-options-reopened.json",options["reopened_sha256"])
        require(archive_options==pinned(native,"shell-options.json",options["live_sha256"]),
                "Live and reopened shell options differ.")
        require(not archive_options["CheckFlowPressure2"],"Imported flow pressure requires its own transfer.")
    else:
        require(definition_sha256,"An older shell archive needs an independently pinned definition.")
        filename,expected = "definition.json",definition_sha256
        definition = pinned(native,filename,expected)
    require(definition_sha256 is None or expected.lower()==definition_sha256.lower(),"Definition fingerprints disagree.")
    for name in ("nodes","elements"):
        for stage in ("live","reopened") if archive else ("reopened",):
            pinned(native,f"mesh-{stage}/{name}.csv",receipt["reopened"][f"{name}_sha256"])
    require((definition["study"],definition["configuration"])==(receipt["study"],receipt["configuration"]) and
            definition["analysis_type"]==1 and definition["mesh_type"] in (1,2) and definition["mesh_quality"]==1,
            "Expected the reopened high-quality shell frequency study.")
    options = definition["options"]
    require(options["UseSoftSpring2"] is False and options["ThermalResults"]==0,
            "Native soft-spring and imported thermal stiffness are outside this transfer.")
    proof = {"study":receipt["study"],"configuration":receipt["configuration"],"mesh_scale":receipt["mesh_scale"],
             "receipt_sha256":receipt_sha256.lower(),"definition_file":filename,"definition_sha256":expected.lower(),
             "cwr_sha256":receipt["cwr_sha256"],"model_sha256":receipt["model_sha256"],
             "mesh_table_hashes":receipt["reopened"],"shell_options":archive_options,
             "native_results_present":archive["native_results_present"] if archive else None}
    return definition,proof


def straight_shell(xyz, items, definition, tolerance):
    shells = [m for m in definition["materials"] if m["State"]==0]
    require(len(shells)==1 and not definition.get("solid_geometry"),
            "Expected one active shell face in a shell-only study.")
    shell = shells[0]
    require(shell["Formulation"]==0 and shell["ShellOffsetOption"]==0 and len(shell["entities"])==1,
            "Expected a single centered thin shell.")
    face = shell["entities"][0]
    require(face["kind"]=="face" and face["surface"]=="plane" and
            np.allclose(np.abs(face["normal"]),[0,0,1],atol=1e-8,rtol=0),
            "Expected a planar shell parallel to global XY.")
    bounds = np.asarray(face["box_m"],dtype=float).reshape(2,3)
    points = np.vstack(list(xyz.values()))
    require(np.isfinite(points).all() and np.allclose([points.min(axis=0),points.max(axis=0)],bounds,atol=tolerance,rtol=0)
            and np.ptp(points[:,2])<=tolerance,"Native shell coordinates differ from the planar CAD bounds.")
    normalized = ordered_elements(xyz,items,"shell",True)
    adjacency = {}
    oriented, areas, negative = [], [], 0
    for eid,nodes in normalized:
        a,b,c = (xyz[n] for n in nodes[:3])
        signed_area = np.cross(b-a,c-a)[2]/2
        require(abs(signed_area)>tolerance**2, f"Degenerate shell triangle {eid}.")
        if signed_area<0:
            nodes = [nodes[k] for k in (0,2,1,5,4,3)]
            negative += 1
        oriented.append((eid,nodes))
        areas.append(abs(signed_area))
        for k,(i,j) in enumerate(TRI_EDGES):
            na,nb,mid = nodes[i],nodes[j],nodes[3+k]
            require(np.linalg.norm(xyz[mid]-(xyz[na]+xyz[nb])/2)<=tolerance,
                    f"Triangle {eid} does not have an affine straight edge.")
            current, owners = adjacency.setdefault(tuple(sorted((na,nb))),(mid,[]))
            require(current==mid and len(owners)<2,"Nonconforming or nonmanifold Tri6 edge.")
            owners.append(eid)
    require({n for _,nodes in oriented for n in nodes}==set(xyz),"Found unused shell mesh nodes.")
    total = math.fsum(areas)
    require(math.isclose(total,face["area_m2"],rel_tol=2e-6),"Tri6 area differs from the CAD shell area.")
    neighbours = {eid:set() for eid,_ in oriented}
    outer = {}
    for pair,(mid,owners) in adjacency.items():
        if len(owners)==1:
            outer[pair]=mid
        else:
            a,b=owners
            neighbours[a].add(b)
            neighbours[b].add(a)
    reachable={oriented[0][0]}
    remaining=list(reachable)
    while remaining:
        other=neighbours[remaining.pop()]-reachable
        reachable.update(other)
        remaining.extend(other)
    require(len(reachable)==len(oriented),"The shell must be edge-connected.")
    evidence = {"face_normal":face["normal"],"CAD_bounds_m":bounds.tolist(),"CAD_area_m2":face["area_m2"],
                "triangulated_area_m2":total,"native_triangle_winding_negative_Z_count":negative,
                "analysis_winding":[0,0,1],"exterior_quadratic_segments":len(outer)}
    return oriented,np.asarray(areas),outer,evidence


def pressure_line(boundary, direction, thickness):
    p = boundary["parameters"]
    require(p["kind"]=="pressure" and p["pressure_type"]=="swsPressureTypeUseReferenceGeometry" and
            p["direction_type"]==1 and not p["nonuniform"] and not p["reverse_direction"],
            f"Unsupported saved edge pressure law for {boundary['Name']}.")
    require(p["unit"] in PRESSURE_TO_PA and math.isfinite(p["value"]) and p["value"]!=0,
            "Expected a nonzero finite pressure in a known unit.")
    ref = boundary["reference"] or {}
    require(ref.get("feature_type")=="RefPlane" and ref.get("plane_transform"),"Missing saved pressure reference plane.")
    signed = np.asarray(direction,dtype=float)
    reference = np.asarray(ref["plane_transform"][:3],dtype=float)
    require(signed.shape==(3,) and np.isfinite(signed).all() and abs(signed[2])<=1e-8 and
            math.isclose(float(np.linalg.norm(signed)),1.,abs_tol=1e-8) and
            np.allclose(signed,math.copysign(1,p["value"])*reference,atol=1e-8,rtol=0),
            f"Checked in-plane pressure direction disagrees with signed Direction 1 for {boundary['Name']}.")
    pa = p["value"]*PRESSURE_TO_PA[p["unit"]]
    return pa, abs(pa)*thickness*signed


def transfer(native, receipt_sha256, direction_card, definition_sha256=None, tolerance=3e-7):
    require(math.isfinite(tolerance) and tolerance>0,"Invalid geometry tolerance in metres.")
    definition, proof = shell_archive(native,receipt_sha256,definition_sha256)
    e,nu,rho,h = section(definition,"shell")
    xyz,raw = load_mesh(native)
    oriented,areas,outer,geometry = straight_shell(xyz,raw,definition,tolerance)
    if proof["shell_options"] is not None:
        saved = proof["shell_options"]
        sides = [face for shell in saved["shells"] for face in shell["sides"]]
        require(len(sides)==1 and sides[0]["side"] in ("swsMeshShellNormalTopFace","swsMeshShellNormalBottomFace")
                and np.allclose(sides[0]["cad_normal"],geometry["face_normal"],atol=1e-8,rtol=0)
                and saved["soft_spring"] is definition["options"]["UseSoftSpring2"],
                "Archived shell orientation or soft-spring readback differs.")
    ids = sorted(xyz)
    index = {n:i for i,n in enumerate(ids)}
    points = np.vstack([xyz[n] for n in ids])
    load = np.zeros_like(points)
    center = points.mean(axis=0)
    actions = [b for b in definition["boundaries"] if b["State"]==0]
    restraints = [b for b in actions if b["Type"]==2]
    pressures = [b for b in actions if b["Type"]==1]
    require(len(actions)==len(restraints)+len(pressures) and all(b["parameters"] and not b.get("detail_error") for b in actions),
            "Only the verified shell fixtures and edge pressures can be transferred.")
    require(set(direction_card["signed_directions"])=={b["Name"] for b in pressures} and
            isinstance(direction_card["provenance"],str) and direction_card["provenance"].strip(),
            "Supply checked signed directions and provenance for the active pressures.")
    selections,loads = [],[]
    for b in actions:
        require(bool(b["selected"]), f"No physical selection for {b['Name']}.")
        segments = set()
        for entity in b["selected"]:
            g = entity["geometry"]
            require(g["kind"]=="edge","Expected a straight exterior CAD edge.")
            nodes, coverage = straight_edge(g,xyz,outer,tolerance)
            require(not entity.get("node_error") and nodes==set(entity["nodes"] or []),
                    f"Native and geometric edge node sets differ for {b['Name']}.")
            fitted = {(*pair,mid) for pair,mid in outer.items() if {*pair,mid}<=nodes}
            require(not segments & fitted,f"Duplicate loaded or constrained segments for {b['Name']}.")
            segments.update(fitted)
            selections.append({"boundary":b["Name"],"nodes":sorted(nodes),"edge_measure":coverage})
        if b["Type"]==1:
            pa,traction = pressure_line(b,direction_card["signed_directions"][b["Name"]],h)
            nodal = np.zeros_like(load)
            for a,b_node,m in sorted(segments):
                length = np.linalg.norm(xyz[b_node]-xyz[a])
                nodal[[index[n] for n in (a,b_node,m)]] += length*LINE_WEIGHTS[:,None]*traction
            load += nodal
            loads.append({"name":b["Name"],"signed_pressure_Pa":pa,"line_force_N_per_m":traction.tolist(),
                          "total_force_N":nodal.sum(axis=0).tolist(),
                          "moment_about_node_centroid_N_m":np.cross(points-center,nodal).sum(axis=0).tolist()})
    dofs,cyl,axis = fixture_dofs({"boundaries":restraints},xyz,{})
    require(not cyl and axis is None and dofs and all(v<={1,2,3} for v in dofs.values()),
            "This shell transfer uses homogeneous Cartesian translational restraints.")
    fixed = {index[node]:v for node,v in dofs.items()}
    span = float(np.max(np.ptp(points,axis=0)))
    rotation = np.cross(np.eye(3)[None,:,:],((points-center)/span)[:,None,:]).transpose(0,2,1)
    rigid = np.concatenate((np.repeat(np.eye(3)[None,:,:],len(ids),axis=0),rotation),axis=2)
    rank = int(np.linalg.matrix_rank(np.array([rigid[i,d-1] for i,v in fixed.items() for d in v])))
    require(rank==6,"Saved translations leave rigid shell degrees of freedom.")
    proof.update(geometry=geometry,mass_kg=float(areas.sum()*h*rho),
                 material={"thickness_m":h,"young_Pa":e,"poisson":nu,"density_kg_m3":rho},
                 selection_coverage=selections,loads=loads,pressure_direction_evidence=direction_card["provenance"],
                 applied_force_N=load.sum(axis=0).tolist(),
                 applied_moment_about_node_centroid_N_m=np.cross(points-center,load).sum(axis=0).tolist(),
                 rigid_restraint_rank=rank,reference_node_centroid_m=center.tolist())
    return ShellModel(ids,points,[(eid,[index[n] for n in nodes]) for eid,nodes in oriented],
                      areas,h,e,nu,rho,fixed,load,proof)


def deck(model, count, include_geometric_stiffness):
    lines = ["*HEADING","Reopened SOLIDWORKS thin shell (m N kg s)","*NODE,NSET=ALLNODES"]
    lines.extend(",".join((str(i),*(f"{v:.11e}" for v in p))) for i,p in enumerate(model.xyz,1))
    lines.append("*ELEMENT,TYPE=S6,ELSET=BODY")
    lines.extend(",".join(map(str,(eid,*(n+1 for n in ids)))) for eid,ids in model.elements)
    lines += ["*MATERIAL,NAME=SHELL","*ELASTIC",f"{model.young:.12g},{model.poisson:.12g}","*DENSITY",
              f"{model.density:.12g}","*SHELL SECTION,ELSET=BODY,MATERIAL=SHELL",f"{model.thickness:.12g}","*BOUNDARY"]
    lines.extend(f"{i+1},{dof},{dof}" for i,ds in sorted(model.fixed.items()) for dof in sorted(ds))
    loaded = np.any(model.load)
    if loaded:
        lines += ["*STEP,NLGEOM","*STATIC","1.,1.,1e-6,1.","*CLOAD"]
        lines.extend(f"{i+1},{j+1},{model.load[i,j]:.12e}" for i,j in np.argwhere(model.load))
        lines += ["*NODE FILE,OUTPUT=2D","U,RF","*EL FILE","S","*EL PRINT,ELSET=BODY","S","*END STEP"]
    lines += ["*STEP,PERTURBATION" if loaded and include_geometric_stiffness else "*STEP",
              "*FREQUENCY",str(count),"*NODE FILE,OUTPUT=2D","U","*END STEP"]
    return "\n".join(lines)+"\n"


def gauss_resultants(path,model):
    # CalculiX S6 expands to a wedge with three triangle points in each thickness plane.
    rows,collecting = {},False
    for line in path.read_text(encoding="ascii",errors="replace").splitlines():
        if line.strip().startswith("stresses (elem, integ.pnt."):
            collecting = math.isclose(number(line.split()[-1]),1.,abs_tol=1e-10)
            if collecting:
                rows = {}
        elif collecting and line.strip():
            pieces = line.split()
            if pieces[0].isdigit() and len(pieces)>=8:
                eid,ip = map(int,pieces[:2])
                points = rows.setdefault(eid,{})
                require(ip not in points,"Duplicate integration point in the static stress table.")
                points[ip] = [number(pieces[k]) for k in (2,3,5)]
            elif rows:
                break
        elif collecting and rows:
            break
    n = []
    for eid,_ in model.elements:
        require(eid in rows and set(rows[eid])==set(range(1,10)),"Incomplete S6 static wedge stress.")
        stresses = np.array([rows[eid][i] for i in range(1,10)]).reshape(3,3,3)
        n.append(model.thickness * (np.array([5/18,4/9,5/18]) @ stresses.mean(axis=1)))
    return np.average(n, axis=0, weights=model.areas).tolist()


def fields_evidence(model, output, spectrum):
    ids = set(range(1,len(model.ids)+1))
    static,modes = {},{}
    for mode, field, values in read_ascii_frd_fields(output/"shell.frd",{"DISP":3,"FORC":3,"STRESS":6,"ERROR":1}):
        require(set(values)==ids, f"Incomplete {field} coverage of transferred shell nodes.")
        if mode is None:
            static[field] = np.array([values[i] for i in sorted(ids)])
        elif field=="DISP":
            require(mode not in modes,"Duplicate shell displacement mode.")
            modes[mode] = np.array([values[i] for i in sorted(ids)])
    require(set(modes)=={m["mode"] for m in spectrum},"Shell FRD and spectrum modes differ.")
    table = output/"modes.csv"
    with table.open("w",encoding="ascii",newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["mode","native_node","ux","uy","uz"])
        for m in spectrum:
            u = modes[m["mode"]]
            peak = float(np.linalg.norm(u,axis=1).max())
            require(peak>0,"Zero displacement mode.")
            u /= peak
            m["normal_translation_fraction"] = float(np.sum(u[:,2]**2)/np.sum(u*u))
            m["restrained_translation_residual"] = float(max(abs(u[i,d-1]) for i,ds in model.fixed.items() for d in ds))
            writer.writerows((m["mode"],node,*u[i]) for i,node in enumerate(model.ids))
    if not np.any(model.load):
        return None
    require(set(static)>={"DISP","FORC","STRESS"},"Missing converged static shell fields.")
    force = static["FORC"]
    reactions = force-model.load
    fixed = np.zeros_like(reactions,dtype=bool)
    for i,ds in model.fixed.items():
        fixed[i,np.array(sorted(ds))-1]=True
    xyz = model.xyz-model.xyz.mean(axis=0)
    force_scale = np.linalg.norm(model.load,axis=1).sum()
    moment_scale = force_scale*np.max(np.ptp(model.xyz,axis=0))
    f_res = float(np.linalg.norm(force.sum(axis=0))/force_scale)
    m_res = float(np.linalg.norm(np.cross(xyz,force).sum(axis=0))/moment_scale)
    free_res = float(np.linalg.norm(reactions[~fixed])/force_scale)
    require(max(f_res,m_res,free_res)<1e-4,"Shell static reactions do not close the applied loads.")
    return {"total_support_reaction_N":np.where(fixed,reactions,0).sum(axis=0).tolist(),
            "relative_force_residual":f_res,"relative_moment_residual":m_res,
            "relative_free_dof_residual":free_res,
            "preload_peak_translation_m":float(np.linalg.norm(static["DISP"],axis=1).max()),
            "area_average_Nxx_Nyy_Nxy_N_per_m":gauss_resultants(output/"shell.dat",model),
            "read_FRD_scalar_error_block":"ERROR" in static}


def solve(model,output,ccx,sha256,count,with_tangent=True):
    require(digest(ccx)==sha256.lower(),"CalculiX executable fingerprint differs.")
    require(count>0,"Expected a positive mode count.")
    output.mkdir(parents=True)
    active = bool(np.any(model.load) and with_tangent)
    stdout = run_deck(output,ccx,deck(model,count,with_tangent),"shell")
    require((b"Perturbation parameter is active" in stdout)==active,
            "CalculiX does not report the requested tangent step.")
    geometry = check_frd_geometry(output/"shell.inp",output/"shell.frd")
    modes = parse_spectrum(output/"shell.dat")
    require(len(modes)==count,"CalculiX returned an incomplete shell spectrum.")
    balance = fields_evidence(model,output,modes)
    result = {"method":"CalculiX S6 on reopened SOLIDWORKS Tri6","ccx_sha256":sha256.lower(),
              "deck_sha256":digest(output/"shell.inp"),"native_proof":model.proof,
              "frd_geometry":geometry,"frequency_geometric_stiffness":active,
              "static_balance":balance,"native_node_ids":model.ids,"spectrum":modes}
    write(output/"result.json",result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native",type=Path)
    parser.add_argument("directions",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--receipt-sha256",required=True)
    parser.add_argument("--definition-sha256")
    parser.add_argument("--geometry-tolerance-m",type=float,default=3e-7)
    parser.add_argument("--modes",type=int,default=8)
    parser.add_argument("--ccx",type=Path,required=True)
    parser.add_argument("--ccx-sha256",required=True)
    parser.add_argument("--without-geometric-stiffness",action="store_true")
    args = parser.parse_args()
    card = read(args.directions)
    model = transfer(args.native.resolve(),args.receipt_sha256,card,args.definition_sha256,args.geometry_tolerance_m)
    model.proof["pressure_direction_card_sha256"] = digest(args.directions)
    result = solve(model,args.output.resolve(),args.ccx.resolve(),args.ccx_sha256,args.modes,not args.without_geometric_stiffness)
    print(f"{model.proof['study']} at scale {model.proof['mesh_scale']}: {[m['hz'] for m in result['spectrum']]} Hz")


if __name__=="__main__":
    main()
