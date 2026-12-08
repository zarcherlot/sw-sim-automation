"""Measure a stored transient displacement field at an exact physical time after an event."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import sys

import numpy as np

from cylindrical_displacement import FIELD_HEADER, mesh_ids, pinned_bytes, sorted_vectors, table
from planar_displacement import digest, require


def accepted_frame(times, event_time_s, elapsed_ms):
    require(math.isfinite(event_time_s) and math.isfinite(elapsed_ms) and elapsed_ms >= 0.0,
            "Supply a finite event time and nonnegative elapsed milliseconds.")
    require(times.dtype.kind in "fiu" and times.ndim == 1 and len(times)
            and np.all(np.isfinite(times)) and np.all(times[1:] > times[:-1]),
            "Stored physical times must be finite real numbers and strictly increasing.")
    elapsed_s = elapsed_ms / 1000.0
    wanted = event_time_s + elapsed_s
    require(math.isfinite(wanted), "Target clock overflow.")
    # Match the encoding of the requested time, with a window for origin-plus-duration roundoff.
    epsilon = 8 * math.ulp(max(abs(event_time_s), abs(elapsed_s), abs(wanted)))
    if times.dtype.kind == "f" and times.dtype.itemsize < np.dtype(float).itemsize:
        with np.errstate(over="ignore"):
            lower, upper = (times.dtype.type(wanted - epsilon), times.dtype.type(wanted + epsilon))
        matches = np.flatnonzero((times >= lower) & (times <= upper))
    else:
        matches = np.flatnonzero(np.abs(times - wanted) <= epsilon)
    require(len(matches) <= 1, "Requested clock matches more than one stored frame at floating-point precision.")
    if not len(matches):
        i = int(np.searchsorted(times, wanted))
        earlier = float(times[i - 1]) if i > 0 else None
        later = float(times[i]) if i < len(times) else None
        raise ValueError(f"No stored frame at physical time {wanted:.17g} s (bracket: {earlier}, {later} s).")
    return int(matches[0]), wanted, epsilon


def real_array(archive, key):
    raw = archive[key]
    require(raw.dtype.kind in "fiu", f"{key} must have a real numeric dtype.")
    return np.asarray(raw, dtype=float)


def measure(path, expected_sha256, event_time_s, elapsed_ms, probes, axis=None, end_nodes=None):
    path = path.resolve()
    checksum = digest(path)
    require(checksum == expected_sha256.lower(), "Transient archive SHA-256 differs.")
    required = {"time_s", "nodes_id", "xyz0_mm", "u_mm"}
    with np.load(path, allow_pickle=False) as data:
        require(required <= set(data.files), "Expected time_s, nodes_id, xyz0_mm and u_mm in a transient archive.")
        times = data["time_s"]
        index, wanted, epsilon = accepted_frame(times, event_time_s, elapsed_ms)
        ids = data["nodes_id"]
        require(ids.ndim == 1 and len(ids) and ids.dtype.kind in "iu" and np.all(ids > 0)
                and len(np.unique(ids)) == len(ids), "Expected a unique positive integer ID per node.")
        points = real_array(data, "xyz0_mm")
        raw_u = data["u_mm"]
        require(raw_u.dtype.kind in "fiu" and raw_u.shape == (len(times), len(ids), 3)
                and points.shape == (len(ids), 3), "Displacement, coordinate and clock array sizes disagree.")
        displacement = np.asarray(raw_u[index], dtype=float)
        moved = points + displacement
        length = np.linalg.norm(displacement, axis=1)
        require(np.all(np.isfinite(points)) and np.all(np.isfinite(displacement))
                and np.all(np.isfinite(moved)) and np.all(np.isfinite(length)),
                "The selected frame has a nonfinite coordinate or displacement.")

    lookup = {int(node): at for at, node in enumerate(ids)}
    require(len(set(probes)) == len(probes) and all(node in lookup for node in probes),
            "Requested probe node IDs must exist and be unique.")

    def row(at):
        return {
            "node_id": int(ids[at]),
            "reference_xyz_mm": points[at].tolist(),
            "deformed_xyz_mm": moved[at].tolist(),
            "displacement_xyz_mm": displacement[at].tolist(),
            "resultant_mm": float(length[at]),
        }

    def extreme(values, value):
        ties = np.flatnonzero(values == value)
        at = ties[np.argmin(ids[ties])]
        return at, len(ties)

    def resultant_extreme(value):
        at, ties = extreme(length, value)
        return {**row(at), "nodes_at_same_resultant": ties}

    result = {
        "schema_version": 1,
        "source": {"path": path.as_posix(), "bytes": path.stat().st_size, "sha256": checksum},
        "source_frame_index_zero_based": index,
        "clock": {
            "physical_event_time_s": event_time_s,
            "requested_elapsed_ms": elapsed_ms,
            "requested_physical_time_s": wanted,
            "stored_physical_time_s": float(times[index]),
            "stored_elapsed_ms": (float(times[index]) - event_time_s) * 1000.0,
            "floating_point_roundoff_s": epsilon,
            "stored_time_dtype": str(times.dtype),
        },
        "node_count": len(ids),
        "whole_nodal_resultant_mm": {"minimum": resultant_extreme(length.min()), "maximum": resultant_extreme(length.max())},
        "probe_nodes": [row(lookup[node]) for node in probes],
    }
    require(end_nodes is None or axis is not None, "--end-nodes requires --axis.")
    if axis is None:
        return result

    require(len(axis) == 3 and all(math.isfinite(component) for component in axis),
            "Supply a finite three-component axis.")
    scale = max(map(abs, axis))
    require(scale > 0.0, "The projection axis must be nonzero.")
    direction = np.asarray(axis, dtype=float) / scale
    direction /= math.hypot(*direction)
    projected_u = displacement @ direction
    projected_reference = points @ direction
    projected_deformed = moved @ direction
    span = float(projected_deformed.max()) - float(projected_deformed.min())
    require(math.isfinite(span) and np.all(np.isfinite(projected_u))
            and np.all(np.isfinite(projected_reference)) and np.all(np.isfinite(projected_deformed)),
            "The axial projection contains a nonfinite coordinate or displacement.")

    def projected_row(at):
        return {**row(at), "reference_axis_mm": float(projected_reference[at]),
                "deformed_axis_mm": float(projected_deformed[at]),
                "signed_displacement_axis_mm": float(projected_u[at])}

    def projected_extreme(values, value):
        at, ties = extreme(values, value)
        return {**projected_row(at), "nodes_at_same_value": ties}

    magnitude = np.abs(projected_u)
    result["axial_projection"] = {
        "axis_unit_vector": direction.tolist(),
        "whole_nodal_displacement_mm": {
            "minimum": projected_extreme(projected_u, projected_u.min()),
            "maximum": projected_extreme(projected_u, projected_u.max()),
            "maximum_magnitude": {**projected_extreme(magnitude, magnitude.max()), "magnitude_mm": float(magnitude.max())},
        },
        "whole_nodal_deformed_coordinates_mm": {
            "minimum": projected_extreme(projected_deformed, projected_deformed.min()),
            "maximum": projected_extreme(projected_deformed, projected_deformed.max()),
            "span_mm": span,
        },
    }
    if end_nodes is not None:
        require(len(end_nodes) == 2 and end_nodes[0] != end_nodes[1] and all(node in lookup for node in end_nodes),
                "Supply two distinct existing end node IDs in projection order.")
        a, b = (lookup[node] for node in end_nodes)
        reference = float(projected_reference[b]) - float(projected_reference[a])
        relative = float(projected_u[b]) - float(projected_u[a])
        current = float(projected_deformed[b]) - float(projected_deformed[a])
        require(reference > 0.0 and all(map(math.isfinite, (reference, relative, current))),
                "The end nodes must be ordered along the axis and have finite projected separations.")
        result["axial_projection"]["end_pair"] = {
            "first": projected_row(a), "second": projected_row(b),
            "reference_separation_mm": reference, "deformed_separation_mm": current,
            "relative_displacement_mm": relative,
        }
    return result


def pack_native(receipt_path, expected_sha256, output):
    receipt_path = receipt_path.resolve()
    raw = receipt_path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == expected_sha256.lower(), "Drop-study receipt SHA-256 differs.")
    receipt = json.loads(raw)
    require(receipt["schema_version"] == 1 and receipt["result_scope"] == "reopened_nodal_displacements",
            "Expected a reopened drop study with saved displacement frames.")
    archive = receipt["displacement"]
    require(archive["clock"] == "physical_seconds" and archive["frame"] == "model_global",
            "The drop receipt must identify the global physical clock and displacement frame.")

    def file_bytes(ref):
        relative = Path(ref["path"])
        root = receipt_path.parent
        require(not relative.is_absolute() and (root / relative).resolve().is_relative_to(root),
                "A saved drop field path leaves its receipt directory.")
        return pinned_bytes(root, ref)[0]

    mesh = archive["mesh"]
    require(mesh["nodes_sha256"] == archive["nodes"]["sha256"]
            and mesh["elements_sha256"] == archive["elements"]["sha256"],
            "Drop mesh references disagree with the native archive.")
    ids, xyz_m = sorted_vectors(table(file_bytes(archive["nodes"]), "id,x_m,y_m,z_m"))
    require(mesh["nodes"] == len(ids) and mesh["elements"] > 0, "Drop mesh counts disagree.")
    width = min(mesh["element_width"], 11)
    require(width >= 5, "Expected solid tetrahedral connectivity.")
    elements = table(file_bytes(archive["elements"]), "id,"+",".join(f"c{i}" for i in range(1,width)))
    cells = mesh_ids(elements[:, :5])
    require(len(cells) == mesh["elements"] and len(np.unique(cells[:,0])) == len(cells)
            and np.all(np.diff(np.sort(cells[:,1:5], axis=1), axis=1)>0)
            and np.isin(cells[:,1:5], ids).all(), "Drop mesh element counts or corner node IDs differ.")
    if width == 11:
        midsides = elements[:,5:]
        require(np.all(midsides <= 0) or (np.isin(mesh_ids(midsides),ids).all()
                and np.all(np.diff(np.sort(mesh_ids(elements[:,1:]),axis=1),axis=1)>0)),
                "Drop mesh midside node IDs differ.")
    frames = archive["frames"]
    require(frames and [row["step"] for row in frames] == list(range(1, len(frames) + 1)),
            "Expected the consecutive native saved step numbers.")
    times = np.array([row["time_s"] for row in frames], dtype=float)
    require(np.isfinite(times).all() and np.all(times[1:] > times[:-1]),
            "Saved native displacement times must strictly increase.")
    displacement = np.empty((len(times), len(ids), 3))
    for index, frame in enumerate(frames):
        field_ids, values = sorted_vectors(table(file_bytes(frame), FIELD_HEADER))
        require(np.array_equal(ids, field_ids), f"Drop step {frame['step']} differs from the native mesh node IDs.")
        displacement[index] = values
    xyz_mm = xyz_m * 1000.
    require(np.isfinite(xyz_mm).all(), "Drop coordinates cannot be represented in millimetres.")
    with output.open("xb") as stream:
        np.savez_compressed(stream, time_s=times, nodes_id=ids, xyz0_mm=xyz_mm, u_mm=displacement,
                            source_receipt_sha256=expected_sha256.lower())


def main():
    if sys.argv[1:2] == ["pack-native"]:
        parser = argparse.ArgumentParser(description="Package verified native drop frames for physical-time measurement.")
        parser.add_argument("receipt", type=Path)
        parser.add_argument("--sha256", required=True)
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args(sys.argv[2:])
        try:
            pack_native(args.receipt, args.sha256, args.output)
        except (OSError, TypeError, ValueError, KeyError) as error:
            print(error, file=sys.stderr)
            return 2
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--event-time-s", type=float, required=True)
    parser.add_argument("--elapsed-ms", type=float, required=True)
    parser.add_argument("--probe-node", action="append", default=[], type=int)
    parser.add_argument("--axis", nargs=3, type=float, metavar=("X", "Y", "Z"),
                        help="Project displacements and deformed coordinates along this oriented global axis.")
    parser.add_argument("--end-nodes", nargs=2, type=int, metavar=("FIRST", "SECOND"),
                        help="Report separation and second-minus-first displacement of two bound material probes.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = measure(args.archive, args.sha256, args.event_time_s, args.elapsed_ms, args.probe_node,
                         args.axis, args.end_nodes)
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
    except (OSError, TypeError, ValueError, KeyError) as error:
        print(error, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
