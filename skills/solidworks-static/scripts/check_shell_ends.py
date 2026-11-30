"""Compare two physical end boundaries of a single STEP sheet and a reopened SOLIDWORKS part."""
import argparse
import hashlib
import json
import math
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

from OCP.BRep import BRep_Tool
from OCP.BRepGProp import BRepGProp
from OCP.GProp import GProp_GProps
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID, TopAbs_VERTEX
from OCP.TopExp import TopExp
from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape, TopTools_IndexedMapOfShape
from OCP.TopoDS import TopoDS

from step_sections import bounds, items, read_step


def fingerprint(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def write(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf-8")


def read_sheet(step):
    shape=read_step(step)
    if items(shape,TopAbs_SOLID) or len(items(shape,TopAbs_SHELL))!=1:
        raise ValueError("Expected one STEP sheet and no solid bodies")
    return shape


def free_edges(shape):
    adjacency=TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapesAndAncestors_s(shape,TopAbs_EDGE,TopAbs_FACE,adjacency)
    vertices=TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(shape,TopAbs_VERTEX,vertices)
    for i in range(1,adjacency.Extent()+1):
        if adjacency.FindFromIndex(i).Extent()!=1:
            continue
        edge=TopoDS.Edge_s(adjacency.FindKey(i))
        box=bounds(edge)
        if box is None:
            continue
        first,last=TopExp.FirstVertex_s(edge),TopExp.LastVertex_s(edge)
        if first.IsNull() or last.IsNull():
            raise ValueError("Missing STEP vertex on a free edge")
        properties=GProp_GProps()
        BRepGProp.LinearProperties_s(edge,properties)
        yield {"ids":[vertices.FindIndex(first),vertices.FindIndex(last)],
               "points_mm":[list(BRep_Tool.Pnt_s(first).Coord()),list(BRep_Tool.Pnt_s(last).Coord())],
               "length_mm":properties.Mass(), "bounding_box_mm":box}


def split_boundaries(edges,axis,stations,band):
    dim="XYZ".index(axis)
    ends=[{"station_mm":station,"edges":[]} for station in stations]
    other=[]
    for edge in edges:
        box=edge["bounding_box_mm"]
        for end in ends:
            station=end["station_mm"]
            if box[dim]>=station-band and box[dim+3]<=station+band:
                end["edges"].append(edge)
                break
        else:
            other.append(edge)
    return ends,other


def source_ends(step,axis,stations,band):
    ends,_=split_boundaries(free_edges(read_sheet(step)),axis,stations,band)
    if any(not e["edges"] for e in ends):
        raise ValueError("One or both STEP stations have no free edges within the given band")
    for end in ends:
        for edge in end["edges"]:
            edge.pop("bounding_box_mm")
    return ends


def describe(end):
    graph,positions=defaultdict(list),{}
    total=0.0
    for edge in end["edges"]:
        a,b=edge["ids"]
        graph[a].append(b)
        graph[b].append(a)
        positions[a],positions[b]=edge["points_mm"]
        total+=edge["length_mm"]
    pending=set(graph)
    components=0
    while pending:
        components+=1
        stack=[pending.pop()]
        while stack:
            node=stack.pop()
            for neighbor in graph[node]:
                if neighbor in pending:
                    pending.remove(neighbor)
                    stack.append(neighbor)
    ends=[positions[node] for node in graph if len(graph[node])==1]
    branches=Counter(len(adjacent) for adjacent in graph.values() if len(adjacent)>2)
    return {"edge_count":len(end["edges"]),"length_mm":total,"components":components,
            "terminal_xyz_mm":ends,"branch_degrees":dict(sorted(branches.items()))}


def match_terminals(source,native,tolerance):
    if len(source)!=len(native):
        return False
    candidates=[[j for j,q in enumerate(native) if math.dist(p,q)<=tolerance] for p in source]
    matched={}
    def assign(i,seen):
        for j in candidates[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in matched or assign(matched[j],seen):
                matched[j]=i
                return True
        return False
    return all(assign(i,set()) for i in range(len(source)))


def compare(source,native,length_tol,point_tol):
    a,b=describe(source),describe(native)
    residual=b["length_mm"]-a["length_mm"]
    terminals=match_terminals(a["terminal_xyz_mm"],b["terminal_xyz_mm"],point_tol)
    consistent=(a["components"]==b["components"] and a["branch_degrees"]==b["branch_degrees"]
                and terminals and abs(residual)<=length_tol)
    return {"station_mm":source["station_mm"],"step":a,"native":b,"length_difference_mm":residual,
            "terminal_correspondence":terminals,"measured_boundaries_match":consistent}


def run(args):
    if any(v<=0 or not math.isfinite(v) for v in [args.band_mm,args.length_tol_mm,args.point_tol_mm]):
        raise ValueError("Tolerances must be finite and positive")
    if abs(args.stations_mm[1]-args.stations_mm[0])<=2*args.band_mm:
        raise ValueError("The end bands overlap")
    model_hash=fingerprint(args.model)
    if model_hash!=args.model_sha256.lower():
        raise ValueError("Native model differs from the approved fingerprint")
    step_hash=fingerprint(args.step)
    args.output.mkdir(parents=True,exist_ok=False)
    ends=source_ends(args.step,args.axis,args.stations_mm,args.band_mm)
    write(args.output/"step-ends.json",{"step_sha256":step_hash,"ends":ends})
    request=args.output/"request.json"
    write(request,{"model":str(args.model.resolve()),"model_sha256":model_hash,"axis":args.axis,
        "fixed_mm":args.stations_mm[0],"free_mm":args.stations_mm[1],"end_band_mm":args.band_mm})
    native=args.output/"native"
    with (args.output/"native.log").open("wb") as log:
        code=subprocess.run(["pwsh","-NoProfile","-File",str(args.tool),"-Action","shell-ends",
            "-InputFile",str(request),"-OutputDirectory",str(native),"-NativeWaitSeconds",str(args.wait_seconds)],
            stdout=log,stderr=subprocess.STDOUT,check=False).returncode
    if code:
        raise RuntimeError(f"Native edge reader exited {code}, see native.log")
    result=json.loads((native/"ends.json").read_text(encoding="utf-8-sig"))
    if result["model_sha256"].lower()!=model_hash or result["request_sha256"]!=fingerprint(request):
        raise ValueError("Native edge inventory has different inputs")
    if len(result["ends"])!=len(ends) or any(a["station_mm"]!=b["station_mm"] for a,b in zip(ends,result["ends"])):
        raise ValueError("Native end stations differ")
    pairs=[compare(a,b,args.length_tol_mm,args.point_tol_mm) for a,b in zip(ends,result["ends"])]
    if fingerprint(args.step)!=step_hash or fingerprint(args.model)!=model_hash:
        raise ValueError("Approved geometry changed during the comparison")
    good=all(row["measured_boundaries_match"] for row in pairs)
    write(args.output/"comparison.json",{"step_sha256":step_hash,"model_sha256":model_hash,
          "length_tolerance_mm":args.length_tol_mm,"point_tolerance_mm":args.point_tol_mm,
          "measured_boundaries_match":good,"ends":pairs})
    print("Measured end boundaries match." if good else "Measured end boundaries differ. See comparison.json.")
    return 0 if good else 3


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("step",type=Path)
    p.add_argument("model",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--model-sha256",required=True)
    p.add_argument("--axis",choices=["X","Y","Z"],required=True)
    p.add_argument("--stations-mm",type=float,nargs=2,required=True)
    p.add_argument("--band-mm",type=float,required=True)
    p.add_argument("--length-tol-mm",type=float,required=True)
    p.add_argument("--point-tol-mm",type=float,required=True)
    p.add_argument("--wait-seconds",type=int,default=0)
    p.add_argument("--tool",type=Path,default=Path(__file__).with_name("sw-static.ps1"))
    options=p.parse_args()
    if options.wait_seconds<0:
        p.error("Wait duration must be nonnegative")
    raise SystemExit(run(options))
