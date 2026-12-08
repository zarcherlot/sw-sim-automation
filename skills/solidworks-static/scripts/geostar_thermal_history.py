"""Bind time-dependent GeoStar shell temperatures to a reopened native Tri3 mesh."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from math import dist, isclose
from pathlib import Path
import re

from geostar_beam_history import ACTSET_KEYS, METRES_PER_CM, cards, real, require


def read_csv(payload, columns):
    rows=csv.reader(io.StringIO(payload.decode("utf-8-sig"),newline=""))
    require(tuple(next(rows, ())) == columns, f"Expected native table {','.join(columns)}.")
    output={}
    for line, row in enumerate(rows, 2):
        require(len(row)==len(columns), f"Invalid native CSV row {line}.")
        node=int(row[0])
        require(node>0 and node not in output,f"Invalid or duplicate ID on native CSV row {line}.")
        output[node]=tuple(map(real if columns[1]=="x_m" else int,row[1:]))
    require(output,"Empty native mesh table.")
    return output


def parse_deck(payload):
    """Read only the observed Celsius GeoStar transient SHELL3 export dialect."""
    text=payload.decode("ascii")
    units=re.findall(r"(?im)^\s*C\*\s*Units\s*=\s*(\d+)\s*$",text)
    require(units==["2"],"Expected the verified GeoStar Units=2 shell export.")
    nodes, elements, context = {},{},{}
    curve_points, temperatures, initial_K = {},{},{}
    group = offset = times = reference_temperature = None
    transient=False
    for line,kind,fields in cards(text):
        try:
            if kind=="EGROUP":
                require(group is None and len(fields)>=2 and fields[1]=="SHELL3",
                        "Expected a single SHELL3 element group.")
                group=int(fields[0])
                require(group>0,"Invalid shell group.")
            elif kind=="ND":
                require(len(fields)==4,"Malformed ND.")
                identifier=int(fields[0])
                require(identifier>0 and identifier not in nodes,"Invalid or repeated ND identifier.")
                nodes[identifier]=tuple(METRES_PER_CM*real(x) for x in fields[1:])
            elif kind=="EL":
                require(len(fields)>=7 and fields[1]=="RG" and int(fields[2])==group
                        and fields[3]=="3","Expected one three-node shell element in the declared group.")
                identifier=int(fields[0])
                connectivity=tuple(map(int,fields[4:7]))
                require(identifier>0 and identifier not in elements and len(set(connectivity))==3,
                        "Invalid or repeated shell connectivity.")
                elements[identifier]=connectivity
            elif kind=="ACTSET":
                require(len(fields)==2 and fields[0] in ACTSET_KEYS,"Unexpected active setting.")
                context[fields[0]]=int(fields[1])
            elif kind=="NTND":
                require(len(fields)==2 and context.get("LC")==1 and context.get("TC",0)>0,
                        "Each prescribed temperature must have a positive curve ID in load case 1.")
                node=int(fields[0])
                require(node>0 and node not in temperatures,"Invalid or multiply prescribed node.")
                temperatures[node]=(context["TC"],real(fields[1]))
            elif kind=="CURDEF":
                require(len(fields)>=5 and len(fields)%2==1 and fields[0]=="TIME","Expected CURDEF,TIME pairs.")
                key,start=map(int,fields[1:3])
                require(key>0,"Curve ID must be positive.")
                existing=curve_points.setdefault(key,[])
                require(start==len(existing)+1,"Invalid CURDEF fragment index.")
                existing.extend(zip(map(real,fields[3::2]),map(real,fields[4::2]),strict=True))
            elif kind=="INITIAL":
                require(len(fields)==5 and fields[0]=="TEMP" and fields[1]==fields[2] and fields[3]=="1",
                        "Expected an initial temperature assigned to one node per card.")
                node=int(fields[1])
                value=real(fields[4])
                require(node>0 and node not in initial_K and value>=0,"Invalid or repeated initial temperature.")
                initial_K[node]=value
            elif kind=="TOFFSET":
                require(offset is None and len(fields)==1,"Expected one thermal offset.")
                offset=real(fields[0])
            elif kind=="TREF":
                require(reference_temperature is None and len(fields)==1,"Expected one thermal reference.")
                reference_temperature=real(fields[0])
            elif kind=="TIMES":
                require(times is None and len(fields)==3,"Expected one time interval with an increment.")
                times=tuple(map(real,fields))
            elif kind=="A_THERMAL":
                require(not transient and fields==["T"],"Expected one transient thermal analysis.")
                transient=True
            elif kind not in {"MPROP","RCONST","SB_CONST"}:
                raise ValueError(f"Unsupported card {kind}.")
        except (ValueError,TypeError) as error:
            raise ValueError(f"GeoStar line {line}: {error}") from error
    require(transient and times and times[0]==0. and times[1]>0. and 0.<times[2]<=times[1],
            "Missing or invalid transient analysis time controls.")
    require(offset is not None and isclose(offset,273.15,rel_tol=0.,abs_tol=5e-5),
            "Temperature offset must match the verified Celsius-to-Kelvin export.")
    require(nodes and elements and set(initial_K)==set(nodes) and temperatures and set(temperatures)<=nodes.keys()
            and {node for e in elements.values() for node in e}==set(nodes),
            "Missing mesh, initial temperature coverage or boundary node assignment.")
    active={curve for curve,_ in temperatures.values()}
    require(active<=curve_points.keys(),"A prescribed nodal temperature has no time curve.")
    for key in active:
        points=curve_points[key]
        require(len(points)>=2 and points[0][0]==times[0] and points[-1][0]>=times[1]
                and all(a[0]<b[0] for a,b in zip(points,points[1:]))
                and all(factor>=0 for _,factor in points),
                "Expected continuous time coverage and nonnegative absolute temperature factors.")
    return nodes,elements,temperatures,curve_points,initial_K,times,offset,reference_temperature


def read_history(deck, native_nodes, native_elements, binding, coordinate_tol_m=2e-8):
    """Verify the whole mesh and user-bound boundary selections before decoding absolute temperatures."""
    require(isinstance(binding,dict) and set(binding)=={"sha256","curves"},"Expected pinned mesh and boundary bindings.")
    require(0. < coordinate_tol_m < 1.,"Coordinate tolerance must be positive and less than one metre.")
    hashes={name:hashlib.sha256(data).hexdigest() for name,data in
            (("deck",deck),("nodes",native_nodes),("elements",native_elements))}
    require(binding["sha256"]==hashes,"GeoStar or native mesh digest differs from its binding.")
    coordinates=read_csv(native_nodes,("id","x_m","y_m","z_m"))
    connectivity=read_csv(native_elements,("id","n1","n2","n3"))
    nodes,elements,temperatures,curves,initial,times,offset,tref=parse_deck(deck)
    require(nodes.keys()==coordinates.keys() and elements.keys()==connectivity.keys(),
            "GeoStar and native mesh identifiers differ.")
    gap=max(dist(nodes[node],coordinates[node]) for node in nodes)
    require(gap<=coordinate_tol_m,"GeoStar coordinates differ from the reopened mesh.")
    require(all(sorted(e)==sorted(connectivity[key]) for key,e in elements.items()),
            "GeoStar and native mesh connectivity differ.")
    groups={}
    for node,(key,base) in temperatures.items():
        groups.setdefault(key,{})[node]=base
    require(isinstance(binding["curves"],list),"Expected a list of curve and boundary pairs.")
    bound={}
    for group in binding["curves"]:
        require(isinstance(group,dict) and set(group)=={"curve_id","name","node_ids"},
                "Each boundary needs its curve ID, CAD selection name and native node IDs.")
        curve=group["curve_id"]
        ids=group["node_ids"]
        require(type(curve) is int and curve in groups and curve not in bound and isinstance(group["name"],str)
                and group["name"].strip() and isinstance(ids,list) and all(type(node) is int for node in ids)
                and len(set(ids))==len(ids) and set(ids)==set(groups[curve]),
                "A GeoStar curve binding differs from the independently selected native node IDs.")
        bound[curve]=group["name"]
    require(groups.keys()==bound.keys(),"At least one GeoStar active curve lacks an independently verified selection.")
    boundaries=[]
    for key,assignments in sorted(groups.items()):
        bases=set(assignments.values())
        require(len(bases)==1,"Expected one native Celsius base temperature per selected region.")
        base,=bases
        require(base+offset>=0,"Prescribed base is below absolute zero.")
        temperature_rows=[(time,(base+offset)*factor-offset) for time,factor in curves[key]]
        boundaries.append({"curve_id":key,"name":bound[key],"node_ids":sorted(assignments),
                           "geo_base_temperature_C":base,"time_factors":curves[key],
                           "time_temperature_C":temperature_rows})
    initial_values=sorted(set(initial.values()))
    return {"schema":"geostar-shell-temperature-history/1","inputs_sha256":hashes,
            "mesh":{"units":"m","nodes":len(nodes),"elements":len(elements),
                    "max_native_coordinate_gap_m":gap,"coordinate_tolerance_m":coordinate_tol_m},
            "time_s":{"start":times[0],"end":times[1],"increment":times[2]},
            "offset_K":offset,"raw_thermal_deck_TREF":tref,
            "curve_encoding":"T_C = (GeoStar_NTND_C + TOFFSET) * CURDEF_factor - TOFFSET",
            "initial_C_range":[value-offset for value in (initial_values[0],initial_values[-1])],
            "initial_C_by_node":{node:initial[node]-offset for node in sorted(initial)},
            "boundaries":boundaries}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("deck",type=Path)
    p.add_argument("node_table",type=Path)
    p.add_argument("element_table",type=Path)
    p.add_argument("bindings",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--coordinate-tolerance-m",type=float,default=2e-8)
    args=p.parse_args()
    inputs=[args.deck,args.node_table,args.element_table,args.bindings]
    require(len({path.resolve() for path in [*inputs,args.output]})==5,
            "Provide distinct inputs and a separate output path.")
    result=read_history(*(path.read_bytes() for path in inputs[:3]),
                        json.loads(args.bindings.read_text(encoding="utf-8-sig")),args.coordinate_tolerance_m)
    result["source_files"]={name:path.resolve().as_posix() for name,path in
                              zip(("deck","nodes","elements","bindings"),inputs,strict=True)}
    with args.output.open("x",encoding="utf-8") as stream:
        json.dump(result,stream,ensure_ascii=False,indent=2,allow_nan=False)
        stream.write("\n")
    print(f"Matched {result['mesh']['nodes']} nodes, {result['mesh']['elements']} elements "
          f"and {len(result['boundaries'])} independently bound temperature regions.")


if __name__=="__main__":
    main()
