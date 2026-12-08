"""Integrate steady shell HXEL heat sources by saved face on a matching SI COSMOS FEM deck."""
import argparse
import hashlib
import json
import math
from pathlib import Path

import numpy as np

from steady_shell_thermal import face_heat_load, finite_number, load_mesh, require, table


def audit(nodes_bytes, elements_bytes, deck_bytes, request):
    thickness = finite_number(request["thickness_m"], "Expected positive shell thickness in metres.")
    tol = finite_number(request.get("geometry_tolerance_m", 3e-7), "Expected CAD coordinate tolerance in metres.")
    require(thickness > 0 and tol > 0, "Thickness and coordinate tolerance must be positive.")
    mesh = load_mesh(nodes_bytes, elements_bytes, tol)
    sources = request["heat_sources"]
    require(sources, "Supply heat_sources for the selected CAD faces.")
    _, faces = face_heat_load(mesh, sources, thickness, tol)
    # Localized part names in comments may use a non-ASCII code page; solver records use ASCII.
    lines = deck_bytes.decode("latin-1").splitlines()
    require(lines and lines[0].split() == ["C*", "Units", "=", "0"], "Expected an SI COSMOS deck.")
    nodes, elements, fluxes = {}, {}, {}
    steady = False
    for line in lines:
        row = line.replace(",", " ").split()
        if not row:
            continue
        command = row[0].upper()
        if command == "ND":
            nid = int(row[1])
            require(nid not in nodes and len(row) == 5, "Invalid or repeated SI deck node.")
            nodes[nid] = np.asarray(row[2:], dtype=float)
        elif command == "EL":
            eid, slots = int(row[1]), int(row[4])
            require(eid not in elements and row[2] == "RG" and slots == mesh.nodes.shape[1],
                    "Unexpected SI deck element layout or repeated ID.")
            elements[eid] = list(map(int, row[5:5+slots]))
        elif command == "HXEL":
            eid = int(row[1])
            require(len(row) == 6 and eid not in fluxes and int(row[3]) == 5 and int(row[4]) == eid
                    and int(row[5]) == 1, "Expected one constant shell-face HXEL term per selected element.")
            fluxes[eid] = float(row[2])
        elif command == "A_THERMAL":
            require(row[1:] == ["S"], "A steady thermal deck is required.")
            steady = True
    require(steady and set(nodes) == set(mesh.ids) and set(elements) == set(mesh.element_ids),
            "The steady deck and archived mesh ID sets differ.")
    xyz = np.array([nodes[i] for i in mesh.ids])
    error = float(np.max(np.linalg.norm(xyz - mesh.xyz, axis=1)))
    require(error <= tol, "SI deck and archived node coordinates differ.")
    by_id = {int(e): i for i, e in enumerate(mesh.element_ids)}
    exported = np.array([elements[e] for e in mesh.element_ids])
    archived = table(elements_bytes)
    next(archived)
    require(np.array_equal(exported, np.array(list(archived), dtype=np.int64)[:, 1:]),
            "SI deck and archived native slot order differ.")
    selected = {e for source in sources for e in source["element_ids"]}
    require(set(fluxes) == selected and all(math.isfinite(f) for f in fluxes.values()),
            "HXEL terms must cover exactly the registered source elements once.")
    corners = xyz[mesh.nodes[:, :3]]
    area = np.linalg.norm(np.cross(corners[:, 1]-corners[:, 0], corners[:, 2]-corners[:, 0]), axis=1) / 2
    for source in sources:
        ids = source["element_ids"]
        areas = area[[by_id[e] for e in ids]]
        sheet_flux = np.array([fluxes[e] for e in ids])
        watts = math.fsum(areas*sheet_flux)
        report = faces[source["id"]]
        report.update(deck_area_m2=math.fsum(areas), deck_sheet_source_range_W_per_m2=[float(sheet_flux.min()), float(sheet_flux.max())],
                      deck_power_W=watts, deck_minus_request_W=watts-report["power_W"],
                      deck_average_generation_W_per_m3=watts/(thickness*math.fsum(areas)))
    return {"scope": "SI steady shell HXEL distributed heat only", "faces": faces,
            "deck_total_W": math.fsum(row["deck_power_W"] for row in faces.values()),
            "mesh_nodes": len(nodes), "mesh_elements": len(elements), "HXEL_terms": len(fluxes),
            "max_coordinate_difference_m": error}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("nodes","elements","deck","request"):
        cli.add_argument(name, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    args = cli.parse_args()
    src = {k: getattr(args, k).read_bytes() for k in ("nodes","elements","deck","request")}
    report = audit(src["nodes"],src["elements"],src["deck"],json.loads(src["request"]))
    report["input_sha256"] = {k:hashlib.sha256(v).hexdigest() for k,v in src.items()}
    with args.output.open("x",encoding="utf-8") as stream:
        json.dump(report,stream,ensure_ascii=False,allow_nan=False,indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
