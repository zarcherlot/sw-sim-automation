"""Project a fingerprinted Cartesian nodal stress tensor onto a measured axis."""

import argparse
import csv
from hashlib import sha256
import io
import json
import math
from pathlib import Path
import re


COORDINATES = ("x_m", "y_m", "z_m")
COMPONENTS = ("SX_MPa", "SY_MPa", "SZ_MPa", "TXY_MPa", "TXZ_MPa", "TYZ_MPa")
UNIT_SCALE = {"MPa": 1.0, "psi": 1e6 / 6894.757293168361}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def vector(raw, label):
    require(isinstance(raw, list) and len(raw) == 3
            and all(type(x) in (int, float) and math.isfinite(x) for x in raw),
            f"{label} must contain three finite coordinates")
    return tuple(raw)


def positive(raw, label):
    require(type(raw) in (int, float) and math.isfinite(raw) and raw > 0, f"{label} must be positive and finite")
    return raw


def minus(a, b):
    return tuple(x - y for x, y in zip(a, b))


def cross(a, b):
    x, y, z = a
    i, j, k = b
    return y*k-z*j, z*i-x*k, x*j-y*i


def normal_stress(stress, direction):
    xx, yy, zz, xy, xz, yz = stress
    x, y, z = direction
    return math.fsum((xx*x*x, yy*y*y, zz*z*z, 2*xy*x*y, 2*xz*x*z, 2*yz*y*z))


def read_field(path, expected_digest):
    require(isinstance(expected_digest, str) and re.fullmatch(r"[a-fA-F0-9]{64}", expected_digest),
            "stress_csv.sha256 must be a SHA-256 digest")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected_digest.lower(), "Stress CSV SHA-256 differs")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    columns = reader.fieldnames or []
    require(len(set(columns)) == len(columns) and set(("node", *COORDINATES, *COMPONENTS)) <= set(columns),
            "Expected node, global coordinates in metres, and all six Cartesian stress components in MPa")
    nodes = {}
    for row in reader:
        require(None not in row and all(value is not None for value in row.values()),
                f"Incomplete stress CSV row {reader.line_num}")
        node = int(row["node"])
        require(node > 0 and node not in nodes, f"Invalid or duplicate stress node {node}")
        coords = tuple(float(row[column]) for column in COORDINATES)
        stress = tuple(float(row[column]) for column in COMPONENTS)
        require(all(math.isfinite(x) for x in coords + stress), f"Nonfinite value at node {node}")
        nodes[node] = (coords, stress)
    require(nodes, "Stress CSV contains no nodes")
    return nodes


def select_node(nodes, probe, target, distance_limit):
    key = probe["key"]
    if "node_id" in probe:
        node_id = probe["node_id"]
        require(type(node_id) is int and node_id in nodes, f"{key}: requested node ID is absent")
        distance = math.dist(nodes[node_id][0], target)
        require(distance <= distance_limit, f"{key}: requested node lies outside the 3-D location limit")
        return node_id, distance

    selected = None
    for node_id, (xyz, _) in nodes.items():
        distance = math.dist(xyz, target)
        if distance <= distance_limit:
            require(selected is None, f"{key}: multiple nodes within the 3-D location limit, specify a bound node ID")
            selected = node_id, distance
    require(selected is not None, f"{key}: no node within the 3-D location limit")
    return selected


def evaluate(request_path):
    request_path = Path(request_path).resolve()
    request = json.loads(request_path.read_text(encoding="utf-8-sig"))
    source = request["stress_csv"]
    field = (request_path.parent / source["path"]).resolve()
    expected = source["sha256"]
    points = request["axis_points_m"]
    require(isinstance(points, list) and len(points) == 2, "Supply two distinct reference-axis points")
    origin, endpoint = (vector(p, "Axis point") for p in points)
    delta = minus(endpoint, origin)
    length = positive(math.hypot(*delta), "Reference-axis length")
    axis = tuple(x / length for x in delta)
    axis_limit = positive(request["axis_tolerance_m"], "Axis tolerance")
    unit = request.get("unit", "MPa")
    require(unit in UNIT_SCALE, "Stress output unit must be MPa or psi")
    probes = request["probes"]
    require(isinstance(probes, list) and probes, "Supply at least one probe")
    keys = [probe["key"] for probe in probes]
    require(all(isinstance(key, str) and key.strip() for key in keys) and len(set(keys)) == len(keys),
            "Probe keys must be nonempty and unique")
    nodes = read_field(field, expected)

    results = []
    for probe in probes:
        key = probe["key"]
        target = vector(probe["target_xyz_m"], f"{key} target")
        limit = positive(probe["max_distance_m"], f"{key} location limit")
        node_id, distance = select_node(nodes, probe, target, limit)
        xyz, stress = nodes[node_id]
        offset = minus(xyz, origin)
        cross_axis = cross(axis, offset)
        radius = math.hypot(*cross_axis)
        require(math.isfinite(radius) and radius > axis_limit, f"{key}: cylindrical stress is undefined on the axis")
        radial = tuple(x / radius for x in cross(cross_axis, axis))
        tangential = cross(axis, radial)
        result = {
            "key": key, "node_id": node_id, "location_rule": "bound_node_id" if "node_id" in probe else "unique_3D_match",
            "target_xyz_m": target, "actual_xyz_m": xyz, "distance_to_target_m": distance, "max_distance_m": limit,
            "radius_m": radius, "axial_coordinate_m": math.fsum(a*d for a, d in zip(axis, offset)),
            "radial_direction_global": radial, "tangential_direction_global": tangential,
            "radial_stress": normal_stress(stress, radial)*UNIT_SCALE[unit],
            "tangential_stress": normal_stress(stress, tangential)*UNIT_SCALE[unit],
        }
        require(math.isfinite(result["radial_stress"]) and math.isfinite(result["tangential_stress"])
                and math.isfinite(result["axial_coordinate_m"]), f"{key}: projection is out of numerical range")
        results.append(result)

    return {"schema_version": 1, "unit": unit, "axis_points_m": points, "axis_direction_global": axis,
            "axis_tolerance_m": axis_limit, "source": {"path": field.as_posix(), "sha256": expected.lower(),
                "field_recovery_as_supplied": source.get("recovery")}, "probes": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = evaluate(args.request)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write("\n")
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
