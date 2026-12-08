"""Recover an open sheet with a constant line-and-arc section in an approved frame."""
import argparse
import json
import math
import subprocess
from pathlib import Path
from types import SimpleNamespace

from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeVertex, BRepBuilderAPI_Transform
from OCP.BRepExtrema import BRepExtrema_DistShapeShape
from OCP.BRepGProp import BRepGProp
from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Cylinder, GeomAbs_Line, GeomAbs_Plane
from OCP.GProp import GProp_GProps
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
from OCP.TopoDS import TopoDS
from OCP.gp import gp_Dir, gp_Pln, gp_Pnt, gp_Trsf

import check_shell_ends
from check_shell_ends import fingerprint, write
from step_sections import bounds, intersection, items


def ordered_chain(curves,tolerance):
    vertices,incidence=[],[]
    pairs=[]
    for row in curves:
        ends=[]
        for point in (row["a"],row["b"]):
            hits=[i for i,p in enumerate(vertices) if math.dist(point,p)<=tolerance]
            if len(hits)>1:
                raise ValueError("Ambiguous section endpoint within joining tolerance")
            if hits:
                i=hits[0]
            else:
                i=len(vertices)
                vertices.append(point)
                incidence.append([])
            incidence[i].append(len(pairs))
            ends.append(i)
        pairs.append(ends)
    terminals=[i for i,e in enumerate(incidence) if len(e)==1]
    if len(terminals)!=2 or any(len(e)>2 for e in incidence):
        raise ValueError("Expected one unbranched open section chain")
    current=min(terminals,key=lambda i: vertices[i])
    used,ordered=set(),[]
    while True:
        next_edges=[i for i in incidence[current] if i not in used]
        if not next_edges:
            break
        idx,=next_edges
        used.add(idx)
        a,b=pairs[idx]
        other=b if current==a else a
        ordered.append({**curves[idx],"a":vertices[current],"b":vertices[other]})
        current=other
    if len(used)!=len(curves):
        raise ValueError("The section has disconnected curves")
    return ordered


def section(shape,z):
    return intersection(shape,gp_Pln(gp_Pnt(0,0,z),gp_Dir(0,0,1)),z)


def analytic_profile(shape,z,tolerance):
    rows=[]
    for edge in items(section(shape,z),TopAbs_EDGE):
        c=BRepAdaptor_Curve(TopoDS.Edge_s(edge))
        kind={GeomAbs_Line:"line",GeomAbs_Circle:"arc"}.get(c.GetType())
        if kind is None:
            raise ValueError("This builder supports only exact straight segments and circular arcs")
        a,b=c.FirstParameter(),c.LastParameter()
        rows.append({"kind":kind,"a":list(c.Value(a).Coord()[:2]),"b":list(c.Value(b).Coord()[:2]),
                     "middle":list(c.Value((a+b)/2).Coord()[:2])})
    return ordered_chain(rows,tolerance)


def area_mm2(shape):
    props=GProp_GProps()
    BRepGProp.SurfaceProperties_s(shape,props,1e-9)
    return props.Mass()


def maximum_sample_to_trimmed_curves(a,b):
    worst=0.0
    for edge in items(a,TopAbs_EDGE):
        props=GProp_GProps()
        BRepGProp.LinearProperties_s(edge,props)
        curve=BRepAdaptor_Curve(TopoDS.Edge_s(edge))
        n=max(8, math.ceil(props.Mass()/4))
        start,finish=curve.FirstParameter(),curve.LastParameter()
        for i in range(n+1):
            point=curve.Value(start+(finish-start)*i/n)
            distance=BRepExtrema_DistShapeShape(BRepBuilderAPI_MakeVertex(point).Vertex(),b)
            if not distance.IsDone():
                raise ValueError("Unable to compare the original and round-trip sections")
            worst=max(worst,distance.Value())
    return worst


def section_frame(axis, section_x, origin, mid):
    if axis is None and section_x is None and origin is None and mid == 0:
        return None, None
    if (axis is None) != (section_x is None):
        raise ValueError("Specify both the extrusion axis and the section x direction")
    x, z = (1.,0.,0.) if section_x is None else section_x, (0.,0.,1.) if axis is None else axis
    origin = (0.,0.,0.) if origin is None else origin
    if (not all(math.isfinite(value) for value in (*x,*z,*origin)) or
        abs(math.hypot(*x)-1)>1e-8 or abs(math.hypot(*z)-1)>1e-8 or
        abs(sum(a*b for a,b in zip(x,z)))>1e-8):
        raise ValueError("Use perpendicular unit directions and a finite origin")
    y = [z[1]*x[2]-z[2]*x[1],z[2]*x[0]-z[0]*x[2],z[0]*x[1]-z[1]*x[0]]
    center = [a+mid*b for a,b in zip(origin,z)]
    local = gp_Trsf()
    local.SetValues(*(value for row in (x,y,z) for value in (*row,-sum(a*b for a,b in zip(row,center)))))
    return dict(origin_mm=center,section_x=list(x),extrusion_axis=list(z)),local


def execute(args):
    lo,hi=args.stations_mm
    if not all(math.isfinite(x) for x in [lo,hi,args.tol_mm,args.join_mm,args.band_mm,args.length_tol_mm]):
        raise ValueError("All station coordinates and tolerances must be finite")
    if not hi>lo or min(args.tol_mm,args.join_mm,args.band_mm,args.length_tol_mm)<=0:
        raise ValueError("Use increasing axial stations and positive tolerances")
    span=hi-lo
    mid=lo+span/2
    frame, to_local=section_frame(args.axis,args.section_x,args.origin_mm,mid)
    source=args.step.resolve(strict=True)
    original=check_shell_ends.read_sheet(source)
    if to_local is not None:
        original=BRepBuilderAPI_Transform(original,to_local,True).Shape()
    box=bounds(original)
    if abs(box[2]+span/2)>args.band_mm or abs(box[5]-span/2)>args.band_mm:
        raise ValueError("Source axial extent differs from the specified end stations")
    for face in items(original,TopAbs_FACE):
        surface=BRepAdaptor_Surface(TopoDS.Face_s(face))
        if surface.GetType()==GeomAbs_Plane and abs(surface.Plane().Axis().Direction().Z())<1e-9:
            continue
        if surface.GetType()==GeomAbs_Cylinder and abs(surface.Cylinder().Axis().Direction().Z())>1-1e-9:
            continue
        raise ValueError("Found a surface outside the scope of a straight line-and-arc extrusion")
    profile=analytic_profile(original,-span/2+0.137*span,args.join_mm)
    root=args.output.resolve()
    root.mkdir(parents=True,exist_ok=False)
    request=root/"profile.json"
    source_hash=fingerprint(source)
    write(request,{"source":str(source),"source_sha256":source_hash,"span_mm":span,"segments":profile,"frame":frame})
    native=root/"native"
    with (root/"native.log").open("wb") as log:
        code=subprocess.run(["pwsh","-NoProfile","-File",str(args.tool),"-Action","rebuild-prism",
            "-InputFile",str(request),"-OutputDirectory",str(native),"-NativeWaitSeconds",str(args.wait_seconds)],
            stdout=log,stderr=subprocess.STDOUT,check=False).returncode
    if code:
        raise RuntimeError(f"Native sketch/extrusion exited {code}, see native.log")
    evidence=json.loads((native/"import.json").read_text(encoding="utf-8-sig"))
    roundtrip=Path(evidence["exported_step"])
    if fingerprint(roundtrip)!=evidence["exported_step_sha256"] or evidence["source_sha256"]!=source_hash:
        raise ValueError("Round-trip geometry or its source fingerprint differs")
    rebuilt=check_shell_ends.read_sheet(roundtrip)
    if to_local is not None:
        rebuilt=BRepBuilderAPI_Transform(rebuilt,to_local,True).Shape()
    stations=[]
    for fraction in (0.02,0.25,0.5,0.75,0.98):
        z=-span/2+span*fraction
        a,b=section(original,z),section(rebuilt,z)
        if not items(a,TopAbs_EDGE) or not items(b,TopAbs_EDGE):
            raise ValueError("A comparison station does not intersect both sheets")
        stations.append({"z_mm" if frame is None else "axial_offset_mm":z+mid,
                         "max_sample_to_opposite_curve_mm":max(maximum_sample_to_trimmed_curves(a,b),
                                                              maximum_sample_to_trimmed_curves(b,a))})
    area_original,area_rebuilt=area_mm2(original),area_mm2(rebuilt)
    model=Path(evidence["model"])
    if to_local is None:
        edges_ok=check_shell_ends.run(SimpleNamespace(step=source,model=model,output=root/"ends",
            model_sha256=evidence["model_sha256"],axis="Z",stations_mm=[lo,hi],band_mm=args.band_mm,
            point_tol_mm=args.tol_mm,length_tol_mm=args.length_tol_mm,wait_seconds=args.wait_seconds,tool=args.tool))==0
    else:
        first,first_long=check_shell_ends.split_boundaries(check_shell_ends.free_edges(original),"Z",[-span/2,span/2],args.band_mm)
        second,second_long=check_shell_ends.split_boundaries(check_shell_ends.free_edges(rebuilt),"Z",[-span/2,span/2],args.band_mm)
        boundary_pairs=[*zip(first,second), ({"station_mm":None,"edges":first_long},{"station_mm":None,"edges":second_long})]
        checks=[check_shell_ends.compare(a,b,args.length_tol_mm,args.tol_mm) for a,b in boundary_pairs]
        write(root/"boundary-comparison.json",checks)
        inspect=root/"reopened"
        subprocess.run(["pwsh","-NoProfile","-File",str(args.tool),"-Action","inspect","-InputFile",str(model),
                        "-OutputDirectory",str(inspect),"-NativeWaitSeconds",str(args.wait_seconds)],check=True,capture_output=True)
        reopened=json.loads((inspect/"inspection.json").read_text(encoding="utf-8-sig"))
        edges_ok=(reopened["sha256"]==evidence["model_sha256"] and len(reopened["sheets"])==1 and
                  not reopened["bodies"] and evidence["frame"]==frame and all(x["measured_boundaries_match"] for x in checks))
    area_errors=[abs(area_rebuilt-area_original),abs(evidence["surface_area_m2"]*1e6-area_original)]
    good=(edges_ok and max(area_errors)<=args.length_tol_mm*span
          and max(row["max_sample_to_opposite_curve_mm"] for row in stations)<=args.tol_mm
          and fingerprint(source)==source_hash)
    write(root/"verification.json",{"accepted":good,"source_sha256":source_hash,"model_sha256":evidence["model_sha256"],
          "area_step_mm2":area_original,"area_roundtrip_mm2":area_rebuilt,"area_native_mm2":evidence["surface_area_m2"]*1e6,
          "area_tolerance_mm2":args.length_tol_mm*span,"sample_tolerance_mm":args.tol_mm,
          "end_boundaries_match":edges_ok,"stations":stations,"frame":frame})
    print("Reconstruction verified." if good else "Reconstruction differs; see verification.json.")
    return 0 if good else 3


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("--stations-mm",type=float,nargs=2,required=True)
    parser.add_argument("--axis",type=float,nargs=3,help="Global extrusion unit vector")
    parser.add_argument("--section-x",type=float,nargs=3,help="Global unit direction of the section x axis")
    parser.add_argument("--origin-mm",type=float,nargs=3,help="Global position of the axial zero station")
    parser.add_argument("--tol-mm",type=float,required=True)
    parser.add_argument("--join-mm",type=float,required=True)
    parser.add_argument("--band-mm",type=float,required=True)
    parser.add_argument("--length-tol-mm",type=float,required=True)
    parser.add_argument("--wait-seconds",type=int,default=0)
    parser.add_argument("--tool",type=Path,default=Path(__file__).with_name("sw-static.ps1"))
    options=parser.parse_args()
    if options.wait_seconds<0:
        parser.error("Wait duration must be nonnegative")
    raise SystemExit(execute(options))
