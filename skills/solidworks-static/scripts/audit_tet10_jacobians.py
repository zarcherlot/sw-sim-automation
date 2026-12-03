"""Audit Tet10 connectivity, sampled Jacobians, and coordinate rounding in a native CSV export."""

import argparse
import hashlib
import itertools
import json
import math
from pathlib import Path

import numpy as np


EDGES = ((0, 1), (1, 2), (0, 2), (0, 3), (1, 3), (2, 3))
MESH_HEADER = "id,n1,n2,n3,n4,n5,n6,n7,n8,n9,n10"
NODES_HEADER = "id,x_mm,y_mm,z_mm"
BARYCENTRIC_GRADIENT = np.vstack((-np.ones(3), np.eye(3)))
CORNER_BARYCENTRICS = np.eye(4)
NODE_AND_CENTROID = np.vstack((
    CORNER_BARYCENTRICS,
    [(CORNER_BARYCENTRICS[a] + CORNER_BARYCENTRICS[b]) / 2 for a, b in EDGES],
    np.full(4, 0.25),
))
NODE_LABELS = [f"corner-{corner + 1}" for corner in range(4)] + [
    f"edge-{a + 1}-{b + 1}" for a, b in EDGES
] + ["centroid"]
FOUR_POINT = 0.1381966011250105 + CORNER_BARYCENTRICS / math.sqrt(5)
FOUR_POINT_LABELS = [f"four-point-{i + 1}" for i in range(4)]
DET_TERMS = tuple(itertools.permutations(range(3)))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def table(path, header, dtype):
    with path.open(encoding="utf-8-sig") as stream:
        require(stream.readline().strip() == header, f"Unexpected columns in {path.name}")
        data = np.loadtxt(stream, delimiter=",", dtype=dtype, ndmin=2)
    require(len(data) > 0 and data.shape[1] == len(header.split(",")), f"Invalid rows in {path.name}")
    return data


def order_tets(points, raw):
    corners = points[raw[:, :4]]
    ideal = np.stack([(corners[:, a] + corners[:, b]) / 2 for a, b in EDGES], axis=1)
    actual = points[raw[:, 4:]]
    distances = np.linalg.norm(ideal[:, :, None, :] - actual[:, None, :, :], axis=-1)
    score = np.median(distances, axis=0)
    ordering = list(min(itertools.permutations(range(6)), key=lambda cols: score[np.arange(6), cols].sum()))
    fraction = float(np.mean(distances.argmin(axis=2) == ordering))
    require(fraction >= 0.995, "Midside ordering fails the closest-chord-center check")
    columns = np.r_[np.arange(4), 4 + np.asarray(ordering)]
    cells = raw[:, columns]
    corner_pairs = np.asarray(EDGES)
    pairs = np.sort(cells[:, corner_pairs], axis=2).reshape(-1, 2)
    triples = np.unique(np.column_stack((pairs, cells[:, 4:].ravel())), axis=0)
    require(len(np.unique(triples[:, :2], axis=0)) == len(triples) and len(np.unique(triples[:, 2])) == len(triples),
            "Global corner pairs and midside node IDs do not have a one-to-one map")
    require(not np.intersect1d(cells[:, :4], cells[:, 4:]).size, "A native node is both a corner and a midside")
    return cells, {
        "export_columns_for_documented_meshio_order_one_based": (columns + 1).tolist(),
        "closest_chord_midpoint_fraction": fraction, "unique_edges_checked": len(triples),
        "max_assigned_chord_center_offset_mm": float(distances[:, np.arange(6), ordering].max()),
    }


def coordinate_precision(points):
    metres = points / 1000
    single = metres.astype(np.float32)
    finite = np.isfinite(single)
    recovered = single.astype(np.float64)
    round_trip_difference = np.abs(metres - recovered)
    on_lattice = finite & (round_trip_difference <= 4 * np.abs(np.spacing(metres)))
    data = {
        "observed_binary32_metre_lattice_fraction": float(on_lattice.mean()),
        "largest_distance_to_binary32_metre_lattice_m": float(round_trip_difference.max()),
    }
    if not on_lattice.all():
        data["rounding_bound_status"] = "unavailable_for_mixed_or_unknown_source_precision"
        return None, data
    lower = np.nextafter(single, -np.inf, dtype=np.float32).astype(np.float64)
    upper = np.nextafter(single, np.inf, dtype=np.float32).astype(np.float64)
    # Bound rounding of the recorded values, allowing for both adjacent ULPs.
    d_mm = 500 * np.maximum(recovered - lower, upper - recovered) + 1000 * round_trip_difference
    require(np.isfinite(d_mm).all(), "Binary32 rounding bound is nonfinite")
    data["rounding_bound_status"] = "half_ulp_binary32_in_metres_from_observed_lattice"
    data["maximum_coordinate_half_ulp_mm"] = float(d_mm.max())
    return d_mm, data


def gradients(barycentric):
    vertex = (4 * barycentric[:, :, None] - 1) * BARYCENTRIC_GRADIENT[None]
    mids = np.stack([4 * (
        barycentric[:, a, None] * BARYCENTRIC_GRADIENT[b] +
        barycentric[:, b, None] * BARYCENTRIC_GRADIENT[a]
    ) for a, b in EDGES], axis=1)
    return np.concatenate((vertex, mids), axis=1)


def determinant_error(jacobian, coordinate_bound):
    values = np.abs(jacobian)
    error = np.zeros(jacobian.shape[:-2])
    for cols in DET_TERMS:
        a, b, c = [values[..., row, col] for row, col in enumerate(cols)]
        da, db, dc = [coordinate_bound[..., row, col] for row, col in enumerate(cols)]
        # Absolute bound on the change of one triple product under independent interval components.
        error += (da * (b + db) * (c + dc) + a * db * (c + dc) + a * b * dc)
        error += (64 * np.finfo(np.float64).eps) * (a + da) * (b + db) * (c + dc)
    return error


def audit(nodes_path, elements_path):
    node_data = table(nodes_path, NODES_HEADER, np.float64)
    node_data = node_data[np.argsort(node_data[:, 0])]
    element_data = table(elements_path, MESH_HEADER, np.int64)
    ids = node_data[:, 0].astype(np.int64)
    xyz = node_data[:, 1:]
    require(np.all(np.isfinite(node_data)) and np.array_equal(ids, node_data[:, 0])
            and ids.min() > 0 and np.all(np.diff(ids) > 0), "Invalid or duplicate nodes")
    require(np.all(element_data > 0) and len(np.unique(element_data[:, 0])) == len(element_data),
            "Invalid or duplicate elements")
    conn = element_data[:, 1:]
    raw = np.searchsorted(ids, conn)
    require(np.all(raw < len(ids)) and np.array_equal(ids[raw], conn), "A Tet10 refers to an unknown node ID")
    require(np.all(np.diff(np.sort(raw, axis=1), axis=1) > 0) and np.unique(raw).size == len(ids),
            "A Tet10 repeats a node or an exported node has no incident element")
    cells, topology = order_tets(xyz, raw)
    d_mm, precision = coordinate_precision(xyz)
    sample_barycentric = np.concatenate((NODE_AND_CENTROID, FOUR_POINT))
    labels = NODE_LABELS + FOUR_POINT_LABELS
    deriv = gradients(sample_barycentric)
    min_samples = np.full(len(labels), np.inf)
    node_nonpositive, four_point_nonpositive, nonpositive = set(), set(), {}
    uncertain_negative_or_zero = 0
    all_sign_counts = {"positive": 0, "negative": 0}
    for start in range(0, len(cells), 700):
        tags = cells[start:start + 700]
        points = xyz[tags]
        centered = points - points[:, :1]
        orientation = np.linalg.det(centered[:, 1:4])
        require(np.all(np.isfinite(orientation)) and not np.any(orientation == 0), "Singular Tet4 corner geometry")
        all_sign_counts["positive"] += int(np.count_nonzero(orientation > 0))
        all_sign_counts["negative"] += int(np.count_nonzero(orientation < 0))
        jac = np.einsum("eni,qnj->eqij", centered, deriv)
        det = np.linalg.det(jac) * np.sign(orientation[:, None])
        require(np.isfinite(det).all(), "Nonfinite Tet10 Jacobian")
        min_samples = np.minimum(min_samples, det.min(axis=0))
        local_bad, sample_bad = np.nonzero(det <= 0)
        if not len(local_bad):
            continue
        # Shape derivatives sum to zero. The subtraction of a corner from all
        # coordinates leaves the same bound as using the original coordinate errors.
        stable = np.zeros(len(local_bad), dtype=bool)
        bound = None
        corner_stable = None
        if d_mm is not None:
            jac_bound = np.einsum("eni,enj->eij", d_mm[tags[local_bad]], np.abs(deriv[sample_bad]))
            jac_bound += 16 * np.finfo(np.float64).eps * np.einsum(
                "eni,enj->eij", np.abs(centered[local_bad]), np.abs(deriv[sample_bad])
            )
            bound = determinant_error(jac[local_bad, sample_bad], jac_bound)
            corner_error = d_mm[tags[local_bad, 1:4]] + d_mm[tags[local_bad, :1]]
            corner_bound = determinant_error(centered[local_bad, 1:4], corner_error)
            corner_stable = np.abs(orientation[local_bad]) > corner_bound
            stable = (det[local_bad, sample_bad] + bound < 0) & corner_stable
        uncertain_negative_or_zero += int(np.count_nonzero(~stable))
        for i, (local, sample) in enumerate(zip(local_bad, sample_bad)):
            element_id = int(element_data[start + local, 0])
            (node_nonpositive if sample < len(NODE_LABELS) else four_point_nonpositive).add(element_id)
            samples = nonpositive.setdefault(element_id, {
                "element_id": element_id, "corner_centroid_mm": points[local, :4].mean(axis=0).tolist(),
                "exported_node_ids_in_validated_meshio_order": ids[tags[local]].tolist(), "samples": [],
            })["samples"]
            samples.append({
                "evaluation_point": labels[sample],
                "xyz_reference_barycentric": sample_barycentric[sample].tolist(),
                "orientation_adjusted_det_mm3": float(det[local, sample]),
                "absolute_recording_rounding_bound_mm3": float(bound[i]) if bound is not None else None,
                "corner_orientation_stable": bool(corner_stable[i]) if corner_stable is not None else None,
                "negative_despite_recording_rounding_bound": bool(stable[i]) if bound is not None else None,
            })
    return {
        "schema_version": 1, "nodes": {"count": len(ids), "sha256": digest(nodes_path)},
        "elements": {"count": len(cells), "sha256": digest(elements_path)},
        "tested_definition": "Orientation-adjusted Tet10 isoparametric determinant on the recorded coordinates. "
                             "Samples are ten element nodes, centroid, and a separate four-point tetrahedral rule.",
        "sample_labels": labels, "corner_orientation_counts": all_sign_counts,
        "minimum_tested_det_mm3": float(min_samples.min()),
        "minimum_per_sample_mm3": dict(zip(labels, min_samples.tolist())),
        "midside_binding": topology, "coordinate_precision": precision,
        "nonpositive_elements_in_nodes_and_centroid": sorted(node_nonpositive),
        "nonpositive_elements_in_diagnostic_four_point_rule": sorted(four_point_nonpositive),
        "negative_or_zero_samples_with_unestablished_sign_after_recording_rounding": uncertain_negative_or_zero,
        "nonpositive_elements": list(nonpositive.values()),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("export_directory", type=Path)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    result = audit(args.export_directory / "nodes.csv", args.export_directory / "tet10.csv")
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(json.dumps({
        "nodes": result["nodes"]["count"], "elements": result["elements"]["count"],
        "minimum_tested_det_mm3": result["minimum_tested_det_mm3"],
        "nonpositive_elements_at_nodes_and_centroid": result["nonpositive_elements_in_nodes_and_centroid"],
        "nonpositive_elements_at_four_point_rule": result["nonpositive_elements_in_diagnostic_four_point_rule"],
    }))
    return 3 if result["nonpositive_elements"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
