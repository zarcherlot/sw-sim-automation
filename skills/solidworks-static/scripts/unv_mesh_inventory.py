"""Inspect stored mesh connectivity in a UNV file or ZIP archive."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from zipfile import ZipFile, is_zipfile


TETRAHEDRA = {111: (4, 1), 118: (10, 2)}
ELEMENTS_WITH_ORIENTATION_RECORD = {11, 21, 22, 23, 24}


def inventory(stream):
    node_ids = set()
    referenced_nodes = set()
    elements = Counter()
    lower, upper = [math.inf] * 3, [-math.inf] * 3
    dataset = None
    for line in stream:
        record = line.strip()
        if record == b"-1":
            if dataset is None:
                dataset = int(next(stream, b""))
            else:
                dataset = None
            continue
        if not record:
            continue
        if dataset == 2411:
            node_id, _, _, _ = map(int, record.split())
            coords = [float(token.replace(b"D", b"E")) for token in next(stream, b"").split()]
            if node_id <= 0 or node_id in node_ids or len(coords) != 3 or not all(map(math.isfinite, coords)):
                raise ValueError("Invalid or duplicate node record")
            node_ids.add(node_id)
            for axis, value in enumerate(coords):
                lower[axis] = min(lower[axis], value)
                upper[axis] = max(upper[axis], value)
        elif dataset == 2412:
            _, descriptor, _, _, _, arity = map(int, record.split())
            if arity <= 0:
                raise ValueError("Missing element connectivity")
            if descriptor in ELEMENTS_WITH_ORIENTATION_RECORD:
                next(stream, b"")
            connectivity = []
            while len(connectivity) < arity:
                row = next(stream, b"").split()
                if not row or row == [b"-1"]:
                    raise ValueError("Truncated element connectivity")
                connectivity.extend(map(int, row))
            if len(connectivity) != arity or len(set(connectivity)) != arity:
                raise ValueError("Element connectivity conflicts with its header")
            referenced_nodes.update(connectivity)
            elements[descriptor, arity] += 1
    if not node_ids or not elements:
        raise ValueError("Expected nonempty node (2411) and element (2412) datasets")
    if not referenced_nodes.issubset(node_ids):
        raise ValueError("Element connectivity references missing nodes")
    cells = [
        {"descriptor": descriptor, "nodes_per_element": arity, "count": count}
        for (descriptor, arity), count in sorted(elements.items())
    ]
    tetrahedra_by_order = Counter()
    for (descriptor, arity), count in elements.items():
        if descriptor in TETRAHEDRA:
            expected_arity, order = TETRAHEDRA[descriptor]
            if arity != expected_arity:
                raise ValueError("Tetrahedron descriptor and connectivity disagree")
            tetrahedra_by_order[order] += count
    return {
        "nodes": len(node_ids),
        "coordinate_bounds_as_stored": lower + upper,
        "elements": cells,
        "tetrahedra_by_order": dict(sorted(tetrahedra_by_order.items())),
    }


def inspect_mesh(path, member):
    if is_zipfile(path):
        with ZipFile(path) as archive:
            meshes = [name for name in archive.namelist() if name.lower().endswith(".unv")]
            if member is None and len(meshes) == 1:
                member = meshes[0]
            if member not in meshes:
                raise ValueError("Select the UNV member with --member. Available: " + ", ".join(meshes))
            with archive.open(member) as stream:
                return {"source": str(path), "member": member, **inventory(stream)}
    if member is not None:
        raise ValueError("--member requires a ZIP archive")
    with path.open("rb") as stream:
        return {"source": str(path), **inventory(stream)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--member", help="UNV member of a ZIP archive, such as an FCStd document")
    args = parser.parse_args()
    try:
        result = inspect_mesh(args.path.resolve(), args.member)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
