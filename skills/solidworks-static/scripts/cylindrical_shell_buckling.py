"""Dead radial face force and buckling on a reopened quarter-cylindrical shell mesh."""

import argparse
from dataclasses import dataclass
import math
from pathlib import Path
import re

import numpy as np
from numpy.polynomial.legendre import leggauss

from ccx_static_evidence import frd_vectors, number
from modal_ccx import check_frd_geometry, digest, fixture_dofs, read_ascii_frd_fields, require, write
from modal_ccx_prestress import run_deck
from modal_shell_regions import match_fixtures
from shell_buckling import FORCE_UNITS, GEOMETRY_TOL_M, archive, read_triangles, shape, thin_section


@dataclass(frozen=True)
class Cylinder:
    center_xy: np.ndarray
    axial_limits: np.ndarray
    start: np.ndarray
    tangent: np.ndarray
    radius: float
    arc: float

    @property
    def width(self):
        return float(np.diff(self.axial_limits)[0])

    @property
    def area(self):
        return self.arc*self.width

    @property
    def mid_axis(self):
        return np.r_[self.center_xy, self.axial_limits.mean()]

    def angle(self, points):
        offset = np.asarray(points)[..., :2]-self.center_xy
        return np.arctan2(offset@self.tangent, offset@self.start)

    def radial(self, theta):
        return np.cos(theta)[..., None]*self.start+np.sin(theta)[..., None]*self.tangent

    def ideal_wrench(self, force):
        opening = self.arc/self.radius
        integrated_direction = self.start*math.sin(opening)+self.tangent*(1-math.cos(opening))
        resultant = -force/opening*np.r_[integrated_direction, 0.]
        return resultant, np.cross(self.mid_axis,resultant)


def cylinder_geometry(definition, face):
    data = definition.get("cylindrical_midsurface")
    require(data and face["surface"] == "cylinder" and definition.get("contact_sets")==0,
            "Expected one saved cylindrical shell without contact pairs.")
    axis = np.asarray(data["axis"],float)
    point = np.asarray(data["axis_point_m"],float)
    radius = data["radius_m"]
    require(axis.shape == point.shape == (3,) and np.isfinite(np.r_[axis,point,radius]).all() and
            radius>0 and np.allclose(abs(axis),[0,0,1],rtol=0,atol=1e-8),
            "The saved axis must be parallel to model Z.")
    circular = [edge for edge in data["edges"] if edge.get("circle")]
    straight = [edge for edge in data["edges"] if not edge.get("circle")]
    require(len(circular)==2 and len(straight)==2,"Expected two cylindrical rims and two axial generators.")
    arc = circular[0]["length_m"]
    require(abs(arc/radius-math.pi/2)<1e-7,"Expected a quarter circumference.")
    centers = np.array([e["circle"]["center_m"] for e in circular],float)
    require(np.allclose(centers[:,:2],point[:2],rtol=0,atol=GEOMETRY_TOL_M),
            "Arc centers and the saved cylindrical axis differ.")
    for edge in circular:
        circle = edge["circle"]
        require(abs(edge["length_m"]-arc)<GEOMETRY_TOL_M and abs(circle["radius_m"]-radius)<GEOMETRY_TOL_M and
                np.allclose(abs(np.asarray(circle["normal"])),[0,0,1],rtol=0,atol=1e-8),
                "Both loaded rims must have the same radius and arc.")
    rim = np.asarray(circular[0]["ends_m"],float)
    directions = (rim[:,:2]-point[:2])/radius
    cross_z = np.linalg.det(directions)
    require(abs(abs(cross_z)-1)<1e-7 and np.allclose(np.linalg.norm(directions,axis=1),1,atol=1e-7,rtol=0),
            "The cylindrical rim endpoints are not orthogonal.")
    start = directions[0 if cross_z>0 else 1]
    band = Cylinder(point[:2],np.sort(centers[:,2]),start,np.array([-start[1],start[0]]),radius,arc)
    require(band.width>0 and math.isclose(band.area,face["area_m2"],rel_tol=2e-6),
            "Loaded CAD face area differs from the measured cylindrical width times arc.")
    expected_angle = [0,arc/radius]
    for edge in circular:
        ends = np.asarray(edge["ends_m"],float)
        require(np.allclose(np.sort(band.angle(ends)),expected_angle,atol=1e-7,rtol=0) and
                np.allclose(ends[:,2],edge["circle"]["center_m"][2],atol=GEOMETRY_TOL_M,rtol=0),
                "Rim endpoints disagree with the cylindrical sector.")
    for edge in straight:
        a,b = np.asarray(edge["ends_m"],float)
        require(np.linalg.norm(a[:2]-b[:2])<=GEOMETRY_TOL_M and
                abs(np.linalg.norm(a[:2]-point[:2])-radius)<=GEOMETRY_TOL_M and
                np.allclose(np.sort([a[2],b[2]]),band.axial_limits,atol=GEOMETRY_TOL_M,rtol=0) and
                min(abs(band.angle(a)-angle) for angle in expected_angle)<1e-7 and
                abs(edge["length_m"]-band.width)<=GEOMETRY_TOL_M,"A cut is not a full axial generator.")
    return band, straight


def checked_load_and_supports(definition, face, band, straight, xyz, elements):
    active = [entry for entry in definition["boundaries"] if entry["State"]==0]
    supports = [entry for entry in active if entry["Type"]==2]
    loads = [entry for entry in active if entry["Type"]==3]
    require(len(active)==4 and len(supports)==3 and len(loads)==1 and
            all(entry["detail_error"] is None for entry in active),
            "Expected two mirror cuts, one axial gauge and a single face normal force.")
    force, = loads
    frame, = definition["force_coordinate_systems"]
    target, = force["selected"]
    params = force["parameters"]
    require(frame == {"Name":force["Name"],"custom_coordinate_system":False} and
            face["persist_ref"] and target["geometry"]["persist_ref"]==face["persist_ref"] and
            params["force_type"]=="swsForceTypeNormal" and params["unit"] in FORCE_UNITS and
            not (params["nonuniform"] or any(params["components_enabled"]) or any(params["moments_enabled"])),
            "The load must be a uniform normal force on the entire saved shell face.")
    total = params["normal_force_or_torque"]*FORCE_UNITS[params["unit"]]
    require(math.isfinite(total) and total>0,"The saved total force magnitude must be positive.")
    used = set()
    gauges = 0
    for restraint in supports:
        geom, = [selection["geometry"] for selection in restraint["selected"]]
        ref = restraint["reference"]
        args = restraint["parameters"]
        require(args["restraint_type"]=="swsRestraintTypeReferenceGeometry" and args["coordinate_type"]==1 and
                ref and ref["feature_type"]=="RefPlane" and
                np.allclose(ref["plane_transform"][:9],np.eye(3).ravel(),atol=1e-8,rtol=0) and
                not any(args["translation"]+args["rotation"]),"Expected homogeneous global symmetry components.")
        translations = np.flatnonzero(args["translation_enabled"])
        rotations = np.flatnonzero(args["rotation_enabled"])
        if geom["kind"]=="vertex":
            require(np.array_equal(translations,[2]) and len(rotations)==0,"The gauge only restrains axial translation.")
            gauges += 1
            continue
        require(geom["kind"]=="edge" and geom["persist_ref"],"Expected a saved axial mirror edge.")
        matched = [i for i, edge in enumerate(straight) if edge["persist_ref"]==geom["persist_ref"]]
        require(len(matched)==1 and matched[0] not in used,"The fixture does not bind a distinct cylindrical generator.")
        used.add(matched[0])
        radial = (np.array(geom["ends_m"][0][:2])-band.center_xy)/band.radius
        normal_axis = int(np.argmin(abs(radial)))
        require(abs(radial[normal_axis])<1e-7 and np.array_equal(translations,[normal_axis]) and
                np.array_equal(rotations,np.flatnonzero(np.arange(3)!=normal_axis)),
                "The mirror requires its normal translation and both tangential rotations restrained.")
    require(len(used)==2 and gauges==1,"Both axial cuts and one rigid translation gauge are required.")
    model, coverage = match_fixtures({"boundaries":supports},xyz,elements)
    constraints, local, _ = fixture_dofs(model,xyz,{})
    require(not local and len(coverage)==2 and all(row["geometry_nodes"]>=2 for row in coverage),
            "The axial fixtures did not map to the complete native mesh boundary.")
    return total,constraints,coverage


def outward_triangles(band, ids, points, elements, slots):
    theta = band.angle(points)
    axial = points[:,2]
    radial_error = np.max(abs(np.linalg.norm(points[:,:2]-band.center_xy,axis=1)-band.radius))
    lower,upper = band.axial_limits
    require(radial_error<=GEOMETRY_TOL_M and np.min(theta)>=-GEOMETRY_TOL_M/band.radius and
            np.max(theta)<=band.arc/band.radius+GEOMETRY_TOL_M/band.radius and
            np.min(axial)>=lower-GEOMETRY_TOL_M and np.max(axial)<=upper+GEOMETRY_TOL_M,
            "The native mesh departs from the selected cylindrical surface.")
    chart = np.c_[band.radius*theta,axial-lower]
    node_index = {node:i for i,node in enumerate(ids)}
    oriented = []
    permutation = (0,2,1,5,4,3) if slots==6 else (0,2,1)
    for eid,nodes in elements:
        p = chart[[node_index[id_] for id_ in nodes[:3]]]
        if np.linalg.det(p[1:]-p[0])<0:
            nodes = [nodes[i] for i in permutation]
        oriented.append((eid,nodes))
    indices = np.searchsorted(ids,[row for _,row in oriented])
    return chart,oriented,indices,float(radial_error)


def consistent_radial_force(band, chart, indices, force):
    """Integrate total inward scalar force over the exact cylindrical area chart."""
    cells = chart[indices].transpose(0,2,1)
    pressure = force/band.area
    z,w = leggauss(5)
    z,w = (1+z)/2,w/2
    local = np.zeros((*indices.shape,2))
    integrated_area = 0.
    for r,wr in zip(z,w):
        for eta,weta in zip(z,w):
            s = (1-r)*eta
            values,gradient = shape(np.array([1-r-s,r,s]),indices.shape[1])
            det = np.linalg.det(cells@gradient)
            require(np.all(det>0),"Nonpositive triangle Jacobian in the developed cylindrical chart.")
            dA = wr*weta*(1-r)*det
            radial = band.radial((cells@values)[:,0]/band.radius)
            local -= pressure*dA[:,None,None]*values[None,:,None]*radial[:,None,:]
            integrated_area += dA.sum()
    load = np.zeros((len(chart),3))
    np.add.at(load[:,:2],indices.ravel(),local.reshape(-1,2))
    require(math.isclose(band.area,integrated_area,rel_tol=2e-6),"Native triangles do not cover the measured cylinder.")
    return load,float(integrated_area)


def deck(mesh, constraints, load, young, poisson, thickness, modes=None):
    ids,points,elements,slots = mesh
    lines = ["*HEADING","Reopened quarter-cylinder shell in N, m, Pa","*NODE,NSET=RINGNODES"]
    lines.extend(f"{node},{x:.12e},{y:.12e},{z:.12e}" for node,(x,y,z) in zip(ids,points))
    lines.append(f"*ELEMENT,TYPE=S{slots},ELSET=RING")
    lines.extend(",".join(map(str,[key,*nodes])) for key,nodes in elements)
    lines += ["*MATERIAL,NAME=ELASTIC","*ELASTIC",f"{young:.12e},{poisson:.12e}",
              "*SHELL SECTION,ELSET=RING,MATERIAL=ELASTIC",f"{thickness:.12e}","*BOUNDARY"]
    lines.extend(f"{n},{d},{d}" for n,dofs in sorted(constraints.items()) for d in sorted(dofs))
    lines += ["*STEP","*STATIC","1,1,1e-6,1"] if modes is None else ["*STEP","*BUCKLE",f"{modes},1e-8,{4*modes+8},500"]
    lines.append("*CLOAD")
    lines.extend(f"{node},{i},{f:.12e}" for node,fs in zip(ids,load) for i,f in enumerate(fs,1) if abs(f)>1e-20)
    lines += ["*NODE FILE,OUTPUT=2D","U,RF","*EL FILE","S"] if modes is None else ["*NODE FILE,OUTPUT=2D","U"]
    return "\n".join(lines+["*END STEP"])+"\n"


def fields_by_native_id(rows, ids):
    require(rows.keys()==set(ids),"Result field does not cover exactly the transferred native nodes.")
    return np.array([rows[node] for node in ids],float)


def preload_results(output, ids, points, band, load, force, thickness):
    path = output/"preload.frd"
    check_frd_geometry(output/"preload.inp",path)
    result = {}
    for _,name,rows in read_ascii_frd_fields(path,{"DISP":3,"FORC":3,"STRESS":6}):
        require(name not in result,f"Duplicate linear static {name} field.")
        result[name] = fields_by_native_id(rows,ids)
    require(set(result)=={"DISP","FORC","STRESS"},"Missing signed preload fields.")
    radial = band.radial(band.angle(points))
    displacement = np.sum(result["DISP"][:,:2]*radial,axis=1)
    cx,sy = radial.T
    sx,stress_y,_,txy,*_ = result["STRESS"].T
    hoop = sy**2*sx+cx**2*stress_y-2*cx*sy*txy
    reaction = result["FORC"]-load
    force_error = np.linalg.norm((reaction+load).sum(axis=0))/force
    moment_error = np.linalg.norm(np.cross(points-band.mid_axis,reaction+load).sum(axis=0))/(band.radius*force)
    require(max(displacement)<0 and np.median(hoop)<0 and max(force_error,moment_error)<2e-5,
            "Preload did not give inward displacement, hoop compression and force/moment closure.")
    return {
        "median_radial_displacement_m":float(np.median(displacement)),
        "median_hoop_stress_Pa":float(np.median(hoop)),
        "median_hoop_resultant_N_per_m":float(thickness*np.median(hoop)),
        "membrane_hoop_stress_Pa":-force/band.area*band.radius/thickness,
        "global_reaction_N":reaction.sum(axis=0).tolist(),
        "reaction_moment_about_global_origin_Nm":np.cross(points,reaction).sum(axis=0).tolist(),
        "relative_force_residual":float(force_error),"relative_moment_residual":float(moment_error)
    }


def classify_mode(band, points, displacement):
    theta = band.angle(points)
    radial = band.radial(theta)
    ur = np.sum(radial*displacement[:,:2],axis=1)
    ut = np.sum(np.c_[-radial[:,1],radial[:,0]]*displacement[:,:2],axis=1)
    axial = displacement[:,2]-displacement[:,2].mean()
    width = points[:,2]-band.axial_limits.mean()
    energy = np.sum(ur**2+ut**2+axial**2)
    require(energy>0,"Degenerate buckling displacement.")
    candidates = []
    for order in range(0,13,2):
        cosine = np.cos(order*theta)
        for name,profile in (("width-symmetric",cosine),("width-antisymmetric",width*cosine)):
            denominator = np.linalg.norm(ur)*np.linalg.norm(profile)
            correlation = abs(ur@profile)/denominator if denominator>0 else 0.
            candidates.append((float(correlation),order,name))
    correlation,order,family = max(candidates,key=lambda row:row[0])
    return {"radial_order":order,"radial_width_family":family,"radial_correlation":correlation,
            "axial_fraction_without_gauge":float(axial@axial/energy)}


def buckling_results(output, ids, points, band, constraints, force):
    path = output/"buckling.frd"
    check_frd_geometry(output/"buckling.inp",path)
    dat = (output/"buckling.dat").read_text(encoding="ascii",errors="replace")
    start = re.search(r"B\s*U\s*C\s*K\s*L\s*I\s*N\s*G\s+F\s*A\s*C\s*T\s*O\s*R",dat,re.I)
    require(start,"Missing CalculiX buckling factor listing.")
    matches = re.findall(r"^\s*(\d+)\s+([+\-\d.DEded]+)\s*$",dat[start.end():],re.M)
    factors = {int(k):number(value) for k,value in matches}
    require(factors and len(matches)==len(factors) and set(factors)==set(range(1,len(matches)+1)),
            "Invalid CalculiX buckling listing.")
    fields = []
    factor = None
    with path.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("  100CL"):
                factor = number(line[12:24])
            elif line.startswith(" -4  DISP"):
                rows,labels = frd_vectors(stream,3)
                require(labels[:3]==["D1","D2","D3"] and factor is not None,"Missing modal displacement labels.")
                fields.append((factor,fields_by_native_id(rows,ids)))
    require(len(fields)==len(factors)+1 and fields[0][0]==0.,"Missing FRD base field or buckling shapes.")
    index = {n:j for j,n in enumerate(ids)}
    modes = []
    for k,(factor,disp) in enumerate(fields[1:],1):
        require(math.isclose(factor,factors[k],rel_tol=3e-6,abs_tol=1e-9),"FRD and DAT buckling factors differ.")
        peak = np.max(np.linalg.norm(disp,axis=1))
        require(peak>0,"Vanishing displacement mode.")
        residual = max(abs(disp[index[n],d-1]) for n,dofs in constraints.items() for d in dofs if d<=3)/peak
        require(residual<1e-7,"A mode violated the transferred symmetry translations.")
        modes.append({"mode":k,"factor":factor,"reference_radial_total_N":force,
                      "critical_radial_total_N":factor*force,"critical_intensity_N_per_m":factor*force/band.arc,
                      "relative_restraint_residual":float(residual),**classify_mode(band,points,disp)})
    positive = [mode for mode in modes if mode["factor"]>0]
    require(positive,"No positive buckling factor was found in the computed branches.")
    np.savez_compressed(output/"modes.npz",ids=ids,displacements=np.stack([u for _,u in fields[1:]]))
    return modes,min(positive,key=lambda m:m["factor"])


def solve(args):
    export, reopen = args.export.resolve(), args.reopen.resolve()
    definition, receipt, source_digest = archive(export,args.export_sha256,reopen,args.reopen_sha256)
    face, young, poisson, thickness = thin_section(definition)
    band, straight = cylinder_geometry(definition,face)
    ids,points,elements,slots = read_triangles(reopen.parent/"mesh-reopened",receipt,"shell")
    require(definition["mesh_quality"] == int(slots==6),"Native mesh quality and populated node slots differ.")
    chart,oriented,indices,radial_error = outward_triangles(band,ids,points,elements,slots)
    total,constraints,coverage = checked_load_and_supports(definition,face,band,straight,dict(zip(ids,points)),oriented)
    require(np.isfinite(args.force_multiplier) and args.force_multiplier>0 and args.modes>0 and
            args.inward_direction_source.strip(),"Supply the inward load evidence, positive multiplier and positive mode count.")
    force = total*args.force_multiplier
    load,area = consistent_radial_force(band,chart,indices,force)
    resultant,moment = band.ideal_wrench(force)
    calculated = load.sum(axis=0)
    calculated_moment = np.cross(points,load).sum(axis=0)
    require(np.linalg.norm(calculated-resultant)/force<2e-6 and
            np.linalg.norm(calculated_moment-moment)<2e-6*band.radius*force,
            "The consistent nodal loads do not reproduce the cylindrical force and moment.")
    output = args.output.resolve()
    exe = args.ccx.resolve()
    require(digest(exe)==args.ccx_sha256.lower(),"CalculiX executable SHA-256 differs.")
    output.mkdir()
    mesh = ids,points,oriented,slots
    info = {
        "study":definition["study"],"configuration":definition["configuration"],"source_sha256":source_digest,
        "export_sha256":args.export_sha256,"reopen_sha256":args.reopen_sha256,"solver_sha256":args.ccx_sha256,
        "actual_element":f"Tri{slots}","saved_mesh_quality_code":definition["mesh_quality"],
        "nodes":len(ids),"elements":len(elements),"fixture_coverage":coverage,
        "centerline_radius_m":band.radius,"axial_width_m":band.width,"radial_thickness_m":thickness,
        "loaded_midsurface_arc_m":band.arc,"loaded_area_m2":band.area,"integrated_chart_area_m2":area,
        "largest_node_radius_error_m":radial_error,"saved_force_magnitude_N":total,"force_multiplier":args.force_multiplier,
        "reference_radial_total_N":force,"reference_uniform_normal_traction_Pa":force/band.area,
        "reference_intensity_N_per_m":force/band.arc,"signed_reference_intensity_outward_positive_N_per_m":-force/band.arc,
        "consistent_force_N":calculated.tolist(),"consistent_moment_about_origin_Nm":calculated_moment.tolist(),
        "analytic_force_N":resultant.tolist(),"analytic_moment_about_origin_Nm":moment.tolist(),
        "load_direction":"fixed initial inward radial","inward_direction_source":args.inward_direction_source,
        "external_load_tangent":"zero"
    }
    write(output/"transfer.json",info)
    for name,count in (("preload",None),("buckling",args.modes)):
        log = run_deck(output,exe,deck(mesh,constraints,load,young,poisson,thickness,count),name)
        require(b"VERSION 2.23" in log.upper(),"This shell result parser has been validated with CalculiX 2.23.")
    static = preload_results(output,ids,points,band,load,force,thickness)
    modes,governing = buckling_results(output,ids,points,band,constraints,force)
    artifacts = ["transfer.json","preload.inp","preload.frd","preload.stdout","preload.stderr",
                 "buckling.inp","buckling.dat","buckling.frd","buckling.stdout","buckling.stderr","modes.npz"]
    result = {"study":info["study"],"configuration":info["configuration"],"actual_element":info["actual_element"],
              "method":"Independent CalculiX shell on native nodes with linear membrane preload and stress stiffness.",
              "preload":static,"modes":modes,"governing":governing,
              "artifacts":{file:digest(output/file) for file in artifacts}}
    write(output/"result.json",result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export",type=Path)
    parser.add_argument("reopen",type=Path)
    parser.add_argument("ccx",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--export-sha256",required=True)
    parser.add_argument("--reopen-sha256",required=True)
    parser.add_argument("--ccx-sha256",required=True)
    parser.add_argument("--inward-direction-source",required=True)
    parser.add_argument("--force-multiplier",type=float,default=1.)
    parser.add_argument("--modes",type=int,default=6)
    args = parser.parse_args()
    result = solve(args)
    print(f"{result['study']} {result['actual_element']}: {result['governing']['critical_intensity_N_per_m']:.10g} N/m")


if __name__ == "__main__":
    main()
