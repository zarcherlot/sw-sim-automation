"""Audit a conforming ligament and two free lips from CAD face groups in one native Tet10 mesh."""
import argparse
import csv
import json
from collections import Counter
from itertools import combinations
from pathlib import Path

import numpy as np

from audit_tet10_jacobians import EDGES, MESH_HEADER, NODES_HEADER, digest, require, table


def read_mesh(nodes_path, elements_path):
    nodes = table(nodes_path, NODES_HEADER, np.float64)
    elements = table(elements_path, MESH_HEADER, np.float64)
    for raw in (nodes[:, 0], elements):
        require(np.isfinite(raw).all() and np.all(raw >= 1) and np.all(raw <= np.iinfo(np.int32).max)
                and np.array_equal(raw, np.floor(raw)), "Expected positive native integer IDs")
    ids = nodes[:, 0].astype(np.int32)
    cells = elements[:, 1:].astype(np.int32)
    require(len(np.unique(ids)) == len(ids) and np.isfinite(nodes[:, 1:]).all(), "Invalid node table")
    require(len(np.unique(elements[:, 0])) == len(cells), "Duplicate element ID")
    require(np.isin(cells, ids).all() and np.all(np.diff(np.sort(cells, axis=1)) > 0),
            "Unknown or repeated node in a Tet10")
    return dict(zip(ids, nodes[:, 1:])), cells


def read_groups(path, sides, labels, coordinates, tol):
    groups = {(s, label): set() for s in sides for label in labels}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        columns = set(reader.fieldnames or ())
        require({"side", "surface", "node"} <= columns, "Expected side,surface,node columns")
        axes = ("x_mm", "y_mm", "z_mm")
        has_xyz = set(axes) <= columns
        require(has_xyz or not columns.intersection(axes), "Supply all three coordinate columns in mm")
        for row in reader:
            key = row["side"], row["surface"]
            if key not in groups:
                continue
            node = int(row["node"])
            require(node in coordinates, f"Unknown native node {node} on {key}")
            if has_xyz:
                xyz = np.array([float(row[a]) for a in axes])
                require(np.linalg.norm(xyz - coordinates[node]) <= tol, f"Coordinate mismatch for node {node}")
            groups[key].add(node)
    for key, nodes in groups.items():
        require(nodes, f"Missing or empty CAD group {key}")
    return groups


def differences(first, second):
    different = first ^ second
    return {"mismatched_ids": len(different), "example_ids": sorted(different)[:8]}


def tri6_incidence(cells, selected, expected):
    """Count Tet10 owners per complete face; keep each midside associated with its two corners."""
    selected_ids = np.fromiter(selected, dtype=np.int32)
    candidates = cells[np.isin(cells[:, :4], selected_ids).sum(axis=1) >= 3]
    owners = Counter()
    covered = set()
    for corners in combinations(range(4), 3):
        mids = [4 + EDGES.index(edge) for edge in combinations(corners, 2)]
        faces = candidates[:, [*corners, *mids]]
        for row in faces[np.isin(faces, selected_ids).all(axis=1)].tolist():
            edges = sorted((min(a, b), max(a, b), mid)
                           for (a, b), mid in zip(combinations(row[:3], 2), row[3:]))
            face = tuple(sorted(row[:3])) + tuple(mid for a, b, mid in edges)
            owners[face] += 1
            covered.update(row)
    wrong = [face for face, count in owners.items() if count != expected]
    missing = selected - covered
    return {"nodes": len(selected), "tri6_faces": len(owners), "expected_owners": expected,
            "owner_histogram": dict(sorted(Counter(owners.values()).items())),
            "uncovered_nodes": len(missing), "example_uncovered_ids": sorted(missing)[:8],
            "wrong_owner_faces": len(wrong), "example_wrong_owner_faces": wrong[:4],
            "matched": bool(owners) and not missing and not wrong}


def audit(nodes, tet10, faces, sides, lip, ligaments, front=None, coordinate_tol_mm=1e-6):
    labels = [lip, *ligaments] + ([front] if front is not None else [])
    require(len(sides) == 2 and sides[0] != sides[1] and ligaments and len(set(labels)) == len(labels),
            "Select two distinct sides and distinct lip, ligament and optional front labels")
    require(np.isfinite(coordinate_tol_mm) and coordinate_tol_mm >= 0, "Invalid coordinate tolerance")
    paths = {"nodes": nodes, "tet10": tet10, "face_membership": faces}
    hashes = {name: digest(path) for name, path in paths.items()}
    coordinates, cells = read_mesh(nodes, tet10)
    groups = read_groups(faces, sides, labels, coordinates, coordinate_tol_mm)
    lip_sets = [groups[s, lip] for s in sides]
    fronts = [groups[s, lip] & set().union(*(groups[s, label] for label in ligaments)) for s in sides]
    common_lip = lip_sets[0] & lip_sets[1]
    front_checks = [differences(f, common_lip) for f in fronts]
    independent = ([differences(groups[s, front], f) for s, f in zip(sides, fronts)]
                   if front is not None else [])
    exclusive = [len(l - f) for l, f in zip(lip_sets, fronts)]
    skins = [tri6_incidence(cells, l, 1) for l in lip_sets]
    passed = all(fronts) and all(exclusive) and all(skin["matched"] for skin in skins)
    passed = passed and all(d["mismatched_ids"] == 0 for d in front_checks + independent)
    patches = []
    for label in ligaments:
        left, right = (groups[s, label] for s in sides)
        match = differences(left, right)
        # Identical membership needs just one mesh traversal.
        first = tri6_incidence(cells, left, 2)
        second = first if left == right else tri6_incidence(cells, right, 2)
        patches.append({"surface": label, "shared_nodes": len(left & right), **match, "sides": [first, second]})
        passed = passed and left == right and first["matched"] and second["matched"]
    require(all(digest(path) == hashes[key] for key, path in paths.items()), "An input changed during the audit")
    return {"schema": "native-tet10-crack-interface/1", "sha256": hashes, "sides": list(sides),
            "mesh_nodes": len(coordinates), "tet10": len(cells), "lip_surface": lip, "free_lip_skins": skins,
            "front_source": front if front is not None else "intersection of each lip and its ligament groups",
            "front_nodes_by_side": list(map(len, fronts)), "shared_front_nodes": len(fronts[0] & fronts[1]),
            "lip_shared_nodes": len(common_lip), "lip_interior_nodes_by_side": exclusive,
            "front_vs_shared_lip": front_checks, "bound_edge_vs_inferred_front": independent,
            "ligament_patches": patches, "coordinate_tol_mm": coordinate_tol_mm, "matched": passed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nodes", type=Path, required=True, help="Native id,x_mm,y_mm,z_mm table")
    parser.add_argument("--tet10", type=Path, required=True, help="Four corners, then midsides 01,12,02,03,13,23")
    parser.add_argument("--faces", type=Path, required=True, help="CAD membership CSV from the same mesh: side,surface,node")
    parser.add_argument("--sides", nargs=2, required=True, metavar=("FIRST", "SECOND"))
    parser.add_argument("--lip", required=True, help="Free crack-face label on each side")
    parser.add_argument("--ligament", action="append", required=True, help="Intact CAD face pair; repeat for separate patches")
    parser.add_argument("--front", help="Optional independently exported CAD edge label on each side")
    parser.add_argument("--coordinate-tol-mm", type=float, default=1e-6)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = audit(args.nodes, args.tet10, args.faces, args.sides, args.lip, args.ligament,
                       args.front, args.coordinate_tol_mm)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write("\n")
    except (OSError, ValueError, TypeError, csv.Error) as error:
        parser.exit(2, f"{error}\n")
    print(f"Shared front nodes: {result['shared_front_nodes']}. Conforming crack interface: {result['matched']}.")
    return 0 if result["matched"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
