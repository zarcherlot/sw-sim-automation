"""Measure signed tangential displacement on CAD-bound Tet10 cylindrical faces."""
import argparse
from hashlib import sha256
import io
import json
import math
from pathlib import Path

import numpy as np

from audit_tet10_jacobians import EDGES, MESH_HEADER, NODES_HEADER, order_tets, require
from planar_displacement import QUADRATURE


FIELD_HEADER = "id,ux_mm,uy_mm,uz_mm"
FACE_CORNERS = ((0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3))


def pinned_bytes(directory, record):
    path = (directory / record["path"]).resolve()
    payload = path.read_bytes()
    actual = sha256(payload).hexdigest()
    require(actual == record["sha256"].lower(), f"SHA-256 differs for {path.name}")
    return payload, {"path": path.as_posix(), "sha256": actual}


def table(payload, header):
    with io.StringIO(payload.decode("utf-8-sig"), newline="") as stream:
        require(stream.readline().strip() == header, f"Expected {header}")
        values = np.loadtxt(stream, delimiter=",", ndmin=2)
    require(len(values) and values.shape[1] == len(header.split(",")) and np.isfinite(values).all(),
            f"Nonfinite or malformed table for {header}")
    return values


def mesh_ids(values):
    require(np.all((values >= 1) & (values <= np.iinfo(np.int32).max) & (values == np.floor(values))),
            "Expected positive integral native mesh IDs")
    return values.astype(np.int32)


def sorted_vectors(rows):
    ids = mesh_ids(rows[:, 0])
    order = np.argsort(ids)
    ids = ids[order]
    require(np.all(np.diff(ids) > 0), "Duplicate mesh or displacement node ID")
    return ids, rows[order, 1:]


def locate(ids, targets):
    index = np.searchsorted(ids, targets)
    require(np.all(index < len(ids)) and np.array_equal(ids[index], targets), "Unknown node ID in mesh or face selection")
    return index


def exterior_triangles(cells):
    blocks = []
    for a, b, c in FACE_CORNERS:
        mids = [4 + EDGES.index(edge) for edge in ((a, b), (b, c), (a, c))]
        blocks.append(cells[:, [a, b, c, *mids]])
    triangles = np.concatenate(blocks)
    _, indexes, counts = np.unique(np.sort(triangles[:, :3], axis=1), axis=0, return_index=True, return_counts=True)
    require(np.all(counts <= 2), "Nonmanifold Tet10 mesh")
    return triangles[indexes[counts == 1]]


def tri6(r, s):
    a, b, c = 1-r-s, r, s
    shape = [a*(2*a-1), b*(2*b-1), c*(2*c-1), 4*a*b, 4*b*c, 4*c*a]
    gradient = [[1-4*a, 4*b-1, 0, 4*(a-b), 4*c, -4*c],
                [1-4*a, 0, 4*c-1, -4*b, 4*b, 4*(a-c)]]
    return shape, gradient


def samples(coordinates, vectors, faces):
    positions = coordinates[faces]
    shape, gradient = (np.array(rows) for rows in zip(*(tri6(r, s) for r, s, _ in QUADRATURE)))
    tangent = np.einsum("qka,fai->fqki", gradient, positions)
    normals = np.cross(tangent[..., 0, :], tangent[..., 1, :])
    chord = np.cross(positions[:, 1]-positions[:, 0], positions[:, 2]-positions[:, 0])
    require(np.all(np.einsum("fqi,fi->fq", normals, chord) > 0), "Degenerate or folded selected Tri6 face")
    area = np.linalg.norm(normals, axis=-1) * (np.array(QUADRATURE)[:, 2] / 2)
    points = np.einsum("qa,fai->fqi", shape, positions).reshape(-1, 3)
    displacements = np.einsum("qa,fai->fqi", shape, vectors[faces]).reshape(-1, 3)
    return points, displacements, area.ravel()


def radial_tangent(points, origin, axis):
    delta = points-origin
    radial = delta - (delta @ axis)[:, None]*axis
    radii = np.linalg.norm(radial, axis=1)
    require(np.all(np.isfinite(radii) & (radii > 0)), "Cylindrical displacement is undefined on the axis")
    return radii, np.cross(axis, radial/radii[:, None])


def fit_rotation(points, field, weights, axis, radius):
    centroid = np.average(points, axis=0, weights=weights)
    translation = np.average(field, axis=0, weights=weights)
    offset = (points-centroid)/radius
    # The columns are the displacement fields e_i cross offset, for global axis unit vectors e_i.
    rigid = np.cross(np.eye(3)[None, :, :], offset[:, None, :]).transpose(0, 2, 1)
    scale = np.sqrt(weights)
    rotation, _, rank, _ = np.linalg.lstsq((scale[:, None, None]*rigid).reshape(-1, 3),
                                           (scale[:, None]*(field-translation)).ravel(), rcond=None)
    require(rank == 3, "Cannot fit three rotations from the selected surface")
    residual = field - translation - rigid @ rotation
    angular = rotation/radius
    return {"centroid_xyz_mm": centroid.tolist(), "translation_at_centroid_mm": translation.tolist(),
            "rotation_xyz_rad": angular.tolist(), "rotation_about_axis_rad": float(angular @ axis),
            "displacement_fit_rms_mm": float(np.sqrt(np.average(np.sum(residual**2, axis=1), weights=weights)))}


def positive(value, name):
    require(type(value) in (int, float) and math.isfinite(value) and value > 0, f"{name} must be positive")
    return value


def measure_face(coordinates, vectors, region, triangles, origin, axis, spec):
    faces = triangles[np.isin(triangles, region).all(axis=1)]
    require(np.array_equal(np.unique(faces), region), "Selected region is not covered by exterior Tri6 faces")
    radii, directions = radial_tangent(coordinates[region], origin, axis)
    radius = positive(spec["radius_mm"], "CAD radius")
    max_radius_error = float(np.max(np.abs(radii-radius)))
    require(max_radius_error <= positive(spec["radius_tolerance_mm"], "Radius tolerance"),
            "Selected node radii differ from the bound CAD cylinder")
    points, field, weights = samples(coordinates, vectors, faces)
    area = float(weights.sum())
    require(math.isfinite(area) and area > 0, "Invalid cylindrical surface area")

    cad_area, area_difference = None, None
    if "cad_area_mm2" in spec:
        cad_area = positive(spec["cad_area_mm2"], "CAD area")
        area_difference = abs(area-cad_area)/cad_area
        require(area_difference <= positive(spec["area_relative_tolerance"], "Relative CAD area tolerance"),
                "Selected face area differs from the bound CAD cylinder")
    _, quadrature_tangents = radial_tangent(points, origin, axis)
    tangential_nodes = np.einsum("ni,ni->n", vectors[region], directions)
    tangential_field = np.einsum("ni,ni->n", field, quadrature_tangents)
    return {
        "selection": {name:spec[name] for name in ("item", "selection_index", "component")},
        "nodes": len(region), "exterior_triangles": len(faces),
        "cad_radius_mm": radius, "max_node_radius_difference_mm": max_radius_error,
        "mesh_area_mm2": area, "cad_area_mm2": cad_area, "area_relative_difference": area_difference,
        "tangential_node_arithmetic_mean_mm": float(tangential_nodes.mean()),
        "tangential_area_weighted_mean_mm": float(np.average(tangential_field, weights=weights)),
        "tangential_node_range_mm": [float(tangential_nodes.min()), float(tangential_nodes.max())],
        "global_node_arithmetic_mean_xyz_mm": vectors[region].mean(axis=0).tolist(),
        "global_area_weighted_mean_xyz_mm": np.average(field, axis=0, weights=weights).tolist(),
        "rigid_motion_fit": fit_rotation(points, field, weights, axis, radius),
    }


def selected_region(selections, ids, spec):
    keys = ("item", "selection_index", "component")
    matched = [entry for entry in selections if all(entry[key] == spec[key] for key in keys)]
    require(len(matched) == 1, "Expected one CAD-bound node set for the requested item, index and component")
    selected = matched[0]["ids"]
    require(isinstance(selected, list) and selected and all(type(node) is int and node > 0 for node in selected),
            "Expected positive node IDs in the CAD-bound face set")
    return locate(ids, np.unique(selected))


def measure(request_path):
    request_path = Path(request_path).resolve()
    payload = request_path.read_bytes()
    request = json.loads(payload)
    require(request["schema_version"] == 1, "Unsupported cylindrical displacement request")
    sources = {}
    data = {}
    for key in ("nodes", "elements", "displacements", "selection_sets"):
        data[key], sources[key] = pinned_bytes(request_path.parent, request[key])
    ids, coordinates = sorted_vectors(table(data["nodes"], NODES_HEADER))
    field_ids, field = sorted_vectors(table(data["displacements"], FIELD_HEADER))
    require(np.array_equal(ids, field_ids), "Displacement and mesh node ID sets differ")
    elements = mesh_ids(table(data["elements"], MESH_HEADER))
    require(len(np.unique(elements[:, 0])) == len(elements), "Duplicate element ID")
    local = locate(ids, elements[:, 1:])
    require(np.all(np.diff(np.sort(local), axis=1) > 0) and len(np.unique(local)) == len(ids),
            "Invalid cell connectivity or unused mesh nodes")
    ordered, binding = order_tets(coordinates, local)
    exterior = exterior_triangles(ordered)
    selection_data = json.loads(data["selection_sets"])
    require(selection_data["nodes"] == len(ids) and selection_data["elements"] == len(elements),
            "CAD-bound selections are for a different mesh")

    axis_points = np.asarray(request["axis_points_mm"], dtype=float)
    require(axis_points.shape == (2, 3) and np.isfinite(axis_points).all(), "Expected two finite axis points in mm")
    origin, endpoint = axis_points
    direction = endpoint-origin
    axis = direction/positive(float(np.linalg.norm(direction)), "Axis length")
    specs = request["faces"]
    require(isinstance(specs, list) and specs, "Select at least one cylindrical face")
    results = [
        measure_face(coordinates, field, selected_region(selection_data["selection_node_sets"], ids, spec),
                     exterior, origin, axis, spec)
        for spec in specs
    ]
    return {"schema_version": 1, "request_sha256": sha256(payload).hexdigest(), "sources": sources,
            "axis_points_mm": axis_points.tolist(), "axis_direction_global": axis.tolist(),
            "tangent": "axis_direction_global cross local radial unit vector at the undeformed sample",
            "midside_binding": binding, "faces": results}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("request", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    try:
        payload = json.dumps(measure(args.request), indent=2, allow_nan=False)
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload + "\n")
    except (OSError, ValueError, TypeError, KeyError, np.linalg.LinAlgError) as error:
        cli.exit(2, f"Cylindrical displacement measurement failed: {error}\n")
    print(payload)


if __name__ == "__main__":
    main()
