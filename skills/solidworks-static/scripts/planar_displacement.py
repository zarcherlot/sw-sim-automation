"""Measure a signed displacement component on an exterior Tet10 coordinate plane."""
import argparse
import csv
import hashlib
from itertools import permutations
import json
import math
from pathlib import Path
import sys


# Six-point rule on a reference triangle, with normalized weights.
QUADRATURE = (
    (.445948490915965, .445948490915965, .223381589678011),
    (.445948490915965, .108103018168070, .223381589678011),
    (.108103018168070, .445948490915965, .223381589678011),
    (.091576213509771, .091576213509771, .109951743655322),
    (.091576213509771, .816847572980459, .109951743655322),
    (.816847572980459, .091576213509771, .109951743655322),
)
AXES = tuple("xyz")
COMPONENTS = tuple(f"{sign}u{axis}" for sign in ("", "-") for axis in AXES)
TABLES = {"nodes.csv", "tet10.csv", "displacements.csv"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_vectors(path, columns):
    vectors = {}
    with path.open(encoding="utf-8", newline="") as stream:
        rows = csv.reader(stream)
        require(next(rows, None) == columns, f"Unexpected table columns: {path.name}")
        for row in rows:
            require(len(row) == 4, f"Unexpected row width in {path.name}")
            node = int(row[0])
            values = tuple(map(float, row[1:]))
            require(node > 0 and node not in vectors and all(map(math.isfinite, values)),
                    f"Invalid node {node} in {path.name}")
            vectors[node] = values
    return vectors


def order_surface_mids(corners, mids, coordinates):
    vertices = [coordinates[node] for node in corners]
    sides = list(zip(vertices, vertices[1:] + vertices[:1], strict=True))
    midpoints = [tuple((a + b) / 2 for a, b in zip(start, end, strict=True)) for start, end in sides]
    lengths = [math.dist(start, end) for start, end in sides]
    require(all(length > 0 for length in lengths), "Degenerate surface edge")
    scores = {node: [math.dist(coordinates[node], mid) / length
                     for mid, length in zip(midpoints, lengths, strict=True)] for node in mids}
    options = sorted((math.fsum(scores[node][i] ** 2 for i, node in enumerate(order)), order)
                     for order in permutations(mids))
    distance, selected = options[0]
    require(distance + 1e-9 < options[1][0] and all(scores[node][i] < .30 for i, node in enumerate(selected)),
            "Cannot uniquely establish the quadratic edge node order")
    return (*corners, *selected)


def surface_integrals(positions, displacement):
    areas, integrals = [], []
    x, y = zip(*positions, strict=True)
    orientation = None
    for r, s, weight in QUADRATURE:
        a, b, c = 1 - r - s, r, s
        shapes = (a*(2*a - 1), b*(2*b - 1), c*(2*c - 1), 4*a*b, 4*b*c, 4*c*a)
        dr = (1 - 4*a, 4*b - 1, 0, 4*(a - b), 4*c, -4*c)
        ds = (1 - 4*a, 0, 4*c - 1, -4*b, 4*b, 4*(a - c))
        dx_dr, dy_dr = (math.fsum(d*p for d, p in zip(dr, axis, strict=True)) for axis in (x, y))
        dx_ds, dy_ds = (math.fsum(d*p for d, p in zip(ds, axis, strict=True)) for axis in (x, y))
        determinant = dx_dr*dy_ds - dy_dr*dx_ds
        require(math.isfinite(determinant) and determinant != 0, "Degenerate quadratic surface triangle")
        sign = math.copysign(1, determinant)
        require(orientation in (None, sign), "Folded quadratic surface triangle")
        orientation = sign
        area = abs(determinant) * weight / 2
        areas.append(area)
        integrals.append(area * math.fsum(u*n for u, n in zip(displacement, shapes, strict=True)))
    return math.fsum(areas), math.fsum(integrals)


def exterior_faces(path, coordinates, on_plane, expected):
    triangles = set()
    elements = set()
    with path.open(encoding="utf-8", newline="") as stream:
        rows = csv.reader(stream)
        require(next(rows, None) == ["id", *(f"n{i}" for i in range(1, 11))],
                "Unexpected native element table columns")
        for row in rows:
            require(len(row) == 11, "Unexpected Tet10 element row width")
            element, *nodes = map(int, row)
            require(element > 0 and element not in elements and len(set(nodes)) == 10
                    and all(node in coordinates for node in nodes), "Invalid Tet10 connectivity")
            elements.add(element)
            corners = [node for node in nodes[:4] if node in on_plane]
            if len(corners) < 3:
                continue
            require(len(corners) == 3, "A solid element has four corners on the selected plane")
            key = tuple(sorted(corners))
            require(key not in triangles, "Selected plane contains a triangle shared by solid elements")
            triangles.add(key)
            mids = [node for node in nodes[4:] if node in on_plane]
            require(len(mids) == 3, "Expected three quadratic edge nodes on the plane")
            yield order_surface_mids(corners, mids, coordinates)
    require(len(elements) == expected, "Tet10 element count differs from the mesh receipt")


def calculate_mean(directory, *, plane_axis, at_mm, component, tolerance_mm, cad_area_mm2=None):
    """Integrate the complete exterior plane and independently average its unique nodes."""
    require(plane_axis in AXES and component in COMPONENTS, "Invalid plane axis or displacement component")
    require(math.isfinite(at_mm) and math.isfinite(tolerance_mm) and tolerance_mm > 0,
            "Expected a finite plane coordinate and positive tolerance in mm")
    require(cad_area_mm2 is None or math.isfinite(cad_area_mm2) and cad_area_mm2 > 0,
            "CAD area must be positive in mm²")

    directory = Path(directory)
    receipt_path = directory / "displacement-mesh.json"
    raw_receipt = receipt_path.read_bytes()
    receipt = json.loads(raw_receipt)
    require(receipt["schema"] == "native-solid-displacement-mesh/1" and receipt["static_step"] == 1,
            "Expected a step-1 native Tet10 displacement mesh")
    members = receipt["files"]
    require(len(members) == len(TABLES) and {row["path"] for row in members} == TABLES,
            "Unexpected displacement table members")
    for row in members:
        require(digest(directory / row["path"]) == row["sha256"], f"Displacement table changed: {row['path']}")
    xyz = read_vectors(directory / "nodes.csv", ["id", "x_mm", "y_mm", "z_mm"])
    field = read_vectors(directory / "displacements.csv", ["id", "ux_mm", "uy_mm", "uz_mm"])
    require(xyz.keys() == field.keys() and len(xyz) == receipt["nodes"], "Mesh and field node IDs differ")

    normal = AXES.index(plane_axis)
    axes = [i for i in range(3) if i != normal]
    on_plane = {node for node, point in xyz.items() if abs(point[normal] - at_mm) <= tolerance_mm}
    require(on_plane, "No nodes on the selected coordinate plane")
    index = AXES.index(component[-1])
    sign = -1 if component.startswith("-") else 1
    values = {node: sign * field[node][index] for node in on_plane}

    covered = set()
    areas, integrals = [], []
    for face in exterior_faces(directory / "tet10.csv", xyz, on_plane, receipt["elements"]):
        covered.update(face)
        positions = [tuple(xyz[node][axis] for axis in axes) for node in face]
        area, integral = surface_integrals(positions, [values[node] for node in face])
        areas.append(area)
        integrals.append(integral)
    require(covered == on_plane, "Exterior triangles do not cover all nodes on the selected plane")
    area, integral = math.fsum(areas), math.fsum(integrals)
    require(area > 0 and math.isfinite(integral), "Invalid exterior plane integral")
    return {
        "schema_version": 1, "plane_axis": plane_axis, "plane_coordinate_mm": at_mm,
        "plane_tolerance_mm": tolerance_mm, "component": component,
        "surface_nodes": len(on_plane), "surface_triangles": len(areas), "mesh_area_mm2": area,
        "cad_area_mm2": cad_area_mm2,
        "mesh_area_relative_difference": None if cad_area_mm2 is None else abs(area - cad_area_mm2) / cad_area_mm2,
        "integral_displacement_mm3": integral, "area_weighted_mean_mm": integral / area,
        "node_arithmetic_mean_mm": math.fsum(values.values()) / len(values),
        "native_mesh_receipt_sha256": hashlib.sha256(raw_receipt).hexdigest(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory written by read-solid-fields")
    parser.add_argument("--plane-axis", choices=AXES, required=True)
    parser.add_argument("--at-mm", type=float, required=True)
    parser.add_argument("--component", choices=COMPONENTS, required=True)
    parser.add_argument("--tolerance-mm", type=float, required=True)
    parser.add_argument("--cad-area-mm2", type=float)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        result = calculate_mean(args.directory, plane_axis=args.plane_axis, at_mm=args.at_mm,
                                component=args.component, tolerance_mm=args.tolerance_mm,
                                cad_area_mm2=args.cad_area_mm2)
        payload = json.dumps(result, indent=2, allow_nan=False)
        if args.output is not None:
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(payload + "\n")
    except (OSError, ValueError, KeyError, TypeError, csv.Error) as error:
        print(f"Planar displacement measurement failed: {error}", file=sys.stderr)
        return 2
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
