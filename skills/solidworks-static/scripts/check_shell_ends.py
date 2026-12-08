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
from step_sections import ShapeIndex, as_edge, bounds, items, read_step, shape_occurrences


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


def sheet_trim_edges(shape, *, free_only):
    edges = ShapeIndex()
    uses_by_edge = Counter()
    for face in items(shape, TopAbs_FACE):
        for edge in shape_occurrences(face, TopAbs_EDGE):
            uses_by_edge[edges.add(edge)] += 1
    for index, item in enumerate(edges.shapes):
        uses = uses_by_edge[index]
        if free_only and uses != 1:
            continue
        edge = as_edge(item)
        box=bounds(edge)
        if box is not None:
            yield {"edge": edge, "face_uses": uses, "bounding_box_mm": box}


def vertex_map(shape):
    return ShapeIndex(shape_occurrences(shape, TopAbs_VERTEX))


def arc_length(edge):
    properties = GProp_GProps()
    BRepGProp.LinearProperties_s(edge, properties)
    return properties.Mass()


def free_edge_measurement(trim, vertices):
    edge = trim["edge"]
    first, last = TopExp.FirstVertex_s(edge), TopExp.LastVertex_s(edge)
    if first.IsNull() or last.IsNull():
        raise ValueError("Missing STEP vertex on a free edge")
    ends = [vertices.find(vertex) for vertex in (first, last)]
    if None in ends:
        raise ValueError("STEP trim has a vertex outside the sheet topology")
    return {"ids": [index+1 for index in ends],
            "points_mm": [list(BRep_Tool.Pnt_s(first).Coord()), list(BRep_Tool.Pnt_s(last).Coord())],
            "length_mm": arc_length(edge), "bounding_box_mm": trim["bounding_box_mm"]}


def free_edges(shape):
    vertices = vertex_map(shape)
    for trim in sheet_trim_edges(shape, free_only=True):
        yield free_edge_measurement(trim, vertices)


def curve_bounds(edges, *, allow_straight_chords=False):
    boxes = []
    for edge in edges:
        box = edge.get("bounding_box_mm")
        if box is None:
            if not allow_straight_chords or edge["length_mm"] != math.dist(*edge["points_mm"]):
                return None
            # Older inventories recorded only endpoints and arc length.
            axes = list(zip(*edge["points_mm"]))
            box = [min(axis) for axis in axes] + [max(axis) for axis in axes]
        boxes.append(box)
    if boxes:
        return ([min(box[i] for box in boxes) for i in range(3)]
                + [max(box[i] for box in boxes) for i in range(3, 6)])
    return None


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
    shape = read_sheet(step)
    vertices = vertex_map(shape)
    ends, _ = split_boundaries(sheet_trim_edges(shape, free_only=False), axis, stations, band)
    for end in ends:
        trims = end["edges"]
        free = [free_edge_measurement(t, vertices) for t in trims if t["face_uses"] == 1]
        if not free:
            raise ValueError("One or both STEP stations have no free edges within the given band")
        shared = [t for t in trims if t["face_uses"] > 1]
        shared_length = sum(arc_length(t["edge"]) for t in shared)
        # Use each topological trim once, including shared edges and periodic seams.
        end["all_trim_curves"] = {
            "edge_count": len(trims), "shared_or_seam_edge_count": len(shared),
            "shared_or_seam_length_mm": shared_length,
            "length_mm": sum(e["length_mm"] for e in free) + shared_length,
            "bounding_box_mm": curve_bounds(trims),
        }
        end["edges"] = free
    return ends


def describe(end):
    graph,positions=defaultdict(list),{}
    total=0.0
    for i, edge in enumerate(end["edges"]):
        a,b=edge["ids"]
        graph[a].append((b, i))
        graph[b].append((a, i))
        positions[a],positions[b]=edge["points_mm"]
        total+=edge["length_mm"]
    visited=set()
    closed=[]
    components=0
    for first in graph:
        if first in visited:
            continue
        components+=1
        visited.add(first)
        stack=[first]
        indices=set()
        has_terminal=False
        while stack:
            node=stack.pop()
            if len(graph[node])==1:
                has_terminal=True
            for neighbor, i in graph[node]:
                indices.add(i)
                if neighbor not in visited:
                    visited.add(neighbor)
                    stack.append(neighbor)
        if not has_terminal:
            edges = [end["edges"][i] for i in indices]
            closed.append({"bounding_box_mm": curve_bounds(edges, allow_straight_chords=True),
                           "bounds_error_mm": max(edge.get("bounds_error_mm", 0.0) for edge in edges),
                           "length_mm": math.fsum(edge["length_mm"] for edge in edges)})
    ends=[positions[node] for node in graph if len(graph[node])==1]
    branches=Counter(len(adjacent) for adjacent in graph.values() if len(adjacent)>2)
    result = {"edge_count":len(end["edges"]),"length_mm":total,"components":components,
              "terminal_xyz_mm":ends,"branch_degrees":dict(sorted(branches.items())),"closed_components":closed}
    box = curve_bounds(end["edges"])
    if box is not None:
        result["trimmed_curve_bounds_mm"] = box
    if "all_trim_curves" in end:
        result["all_trim_curves"] = end["all_trim_curves"]
    return result


def match_one_to_one(source,native,correspond):
    if len(source)!=len(native):
        return False
    candidates=[[j for j,q in enumerate(native) if correspond(p,q)] for p in source]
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


def match_terminals(source,native,tolerance):
    return match_one_to_one(source,native,lambda p,q: math.dist(p,q)<=tolerance)


def edge_length_diagnostics(source, native, point_tol):
    """Compare arcs whose endpoints identify one edge in both inventories."""
    candidates = defaultdict(list)
    native_uses = Counter()
    for i, edge in enumerate(source, 1):
        start, end = edge["points_mm"]
        for j, other in enumerate(native, 1):
            a, b = other["points_mm"]
            gap = min(max(math.dist(start, a), math.dist(end, b)),
                      max(math.dist(start, b), math.dist(end, a)))
            if gap <= point_tol:
                candidates[i].append((j, gap))
                native_uses[j] += 1

    pairs = []
    for i, matches in candidates.items():
        if len(matches) == 1:
            j, gap = matches[0]
            if native_uses[j] == 1:
                step_length = source[i - 1]["length_mm"]
                native_length = native[j - 1]["length_mm"]
                pairs.append(dict(step_edge=i, native_edge=j, max_endpoint_gap_mm=gap,
                                  step_length_mm=step_length, native_length_mm=native_length,
                                  length_difference_mm=native_length - step_length))
    paired_step = {p["step_edge"] for p in pairs}
    paired_native = {p["native_edge"] for p in pairs}
    return dict(pairs=sorted(pairs, key=lambda p: -abs(p["length_difference_mm"])),
                unpaired_step_edges=sorted(set(range(1, len(source) + 1)) - paired_step),
                unpaired_native_edges=sorted(set(range(1, len(native) + 1)) - paired_native))


def compare(source,native,length_tol,point_tol):
    a,b=describe(source),describe(native)
    residual=b["length_mm"]-a["length_mm"]
    terminals=match_terminals(a["terminal_xyz_mm"],b["terminal_xyz_mm"],point_tol)

    def same_closed_component(left, right):
        p, q = left["bounding_box_mm"], right["bounding_box_mm"]
        uncertainty = left["bounds_error_mm"] + right["bounds_error_mm"]
        return (p is not None and q is not None and abs(left["length_mm"] - right["length_mm"]) <= length_tol
                and all(abs(x - y) + uncertainty <= point_tol for x, y in zip(p, q)))

    closed=match_one_to_one(a["closed_components"],b["closed_components"],same_closed_component)
    consistent=(a["components"]==b["components"] and a["branch_degrees"]==b["branch_degrees"]
                and terminals and closed and abs(residual)<=length_tol)
    return {"station_mm":source["station_mm"],"step":a,"native":b,"length_difference_mm":residual,
            "edge_length_diagnostics":edge_length_diagnostics(source["edges"],native["edges"],point_tol),
            "terminal_correspondence":terminals,"closed_component_correspondence":closed,"measured_boundaries_match":consistent}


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
        "fixed_mm":args.stations_mm[0],"free_mm":args.stations_mm[1],"end_band_mm":args.band_mm,
        "bounds_tolerance_mm":args.point_tol_mm/8})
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
