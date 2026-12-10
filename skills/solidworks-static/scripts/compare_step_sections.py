"""Compare STEP section traces at several stations in a shared CAD frame."""
import argparse
import json
import math
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

from check_shell_ends import fingerprint
from step_sections import measure, section_direction


def station_maps(long_range, short_range, fractions):
    short_stations, candidates, _ = _station_maps_with_ends(long_range, short_range, fractions)
    return short_stations, candidates


def _station_maps_with_ends(long_range, short_range, fractions):
    lo, hi = long_range
    a, b = short_range
    short_span = b - a
    long_span = hi - lo
    short_stations = [a + f * short_span for f in fractions]
    candidates = {}
    mapped_ends = {}
    for reverse in (False, True):
        values = [1 - f for f in fractions] if reverse else fractions
        suffix = "_reversed" if reverse else ""
        alignments = {
            "aligned_lower_end": (lo, short_span),
            "aligned_centers": (lo + (long_span - short_span) / 2, short_span),
            "aligned_upper_end": (hi - short_span, short_span),
            "normalized_span": (lo, long_span),
        }
        if all(lo < station < hi for station in short_stations):
            alignments["same_coordinates"] = (a, short_span)
        for name, (origin, span) in alignments.items():
            stations = tuple(round(origin + f * span, 9) for f in values)
            key = name + suffix
            candidates.setdefault(stations, []).append(key)
            # Keep the analytical transform even when rounding merges sampled station sequences.
            ends = [origin, origin + span]
            mapped_ends[key] = ends[::-1] if reverse else ends
    return short_stations, candidates, mapped_ends


class Trace:
    def __init__(self, curves, transverse, spacing):
        starts, ends = [], []
        for curve in curves:
            points = np.asarray(curve["points_mm"]) @ transverse
            for a, b in zip(points[:-1], points[1:]):
                length = np.linalg.norm(b - a)
                if length > 0:
                    split = np.linspace(a, b, math.ceil(length / spacing) + 1)
                    starts.extend(split[:-1])
                    ends.extend(split[1:])
        if not starts:
            raise ValueError("A station has no sampled section trace")
        self.starts, self.ends = np.asarray(starts), np.asarray(ends)
        distances = np.linalg.norm(self.ends - self.starts, axis=1)
        if np.any(distances == 0):
            raise ValueError("Segment spacing is below the coordinate precision")
        centers = (self.starts + self.ends) / 2
        self.tree = cKDTree(centers)
        self.half_length = distances.max() / 2
        self.probes = np.unique(np.vstack((self.starts, self.ends, centers)), axis=0)

    def distances_to(self, target):
        # A segment can beat the nearest center only within this radius of the probe.
        center_distance, _ = target.tree.query(self.probes)
        radius = np.nextafter(center_distance + target.half_length, np.inf)
        neighbors = target.tree.query_ball_point(self.probes, radius)
        counts = np.array([len(row) for row in neighbors], dtype=np.intp)
        indices = np.concatenate(neighbors).astype(np.intp)
        a = target.starts[indices]
        segments = target.ends[indices] - a
        v = np.repeat(self.probes, counts, axis=0) - a
        projection = np.clip(np.sum(v * segments, axis=1) / np.sum(segments * segments, axis=1), 0, 1)
        distances = np.linalg.norm(v - projection[:, None] * segments, axis=1)
        start = np.cumsum(counts) - counts
        return np.minimum.reduceat(distances, start)


def trace_at(row, transverse, spacing, per_face):
    curves = (curve for face in row["per_face_sections"] for curve in face["curves"]) if per_face else row["curves"]
    try:
        return Trace(curves, transverse, spacing)
    except ValueError as exc:
        raise ValueError(f"Station {row['station_mm']:g} mm: {exc}") from exc


def compare(long, short, axis, long_range, short_range, fractions, tolerance, spacing, deflection, per_face=False, *,
            direction=None):
    if not all(math.isfinite(v) and v > 0 for v in (tolerance, spacing, deflection)):
        raise ValueError("Tolerance, spacing and deflection must be finite and positive")
    lo, hi = long_range
    a, b = short_range
    if not all(math.isfinite(v) for v in (lo, hi, a, b)) or not 0 < b - a <= hi - lo:
        raise ValueError("Ranges must be ascending and the short span must fit inside the long span")
    if len(set(fractions)) != len(fractions) or len(fractions) < 2 or not all(0 < f < 1 for f in fractions):
        raise ValueError("Specify at least two distinct interior station fractions")
    short_stations, candidates, mapped_ends = _station_maps_with_ends(long_range, short_range, sorted(fractions))
    long_stations = sorted({v for stations in candidates for v in stations})
    source_hashes = [fingerprint(path) for path in (long, short)]
    normal = np.asarray(section_direction(axis, direction))
    if axis is None:
        tangent = np.cross(normal, np.eye(3)[np.argmin(np.abs(normal))])
        tangent /= np.linalg.norm(tangent)
        transverse = np.column_stack((tangent, np.cross(normal, tangent)))
    else:
        dim = "XYZ".index(axis)
        transverse = np.eye(3)[:, [i for i in range(3) if i != dim]]
    traces = []
    for path, expected, span, stations in zip((long, short), source_hashes, (long_range, short_range),
                                               (long_stations, short_stations)):
        data = measure(path, axis, stations_mm=stations, deflection=deflection, per_face=per_face, direction=direction)
        if data["sha256"] != expected:
            raise ValueError(f"STEP changed during measurement: {path}")
        if axis is None:
            low, high = data["station_range_mm"]
        else:
            box = data["bounding_box_mm"]
            low, high = box[dim], box[dim + 3]
        if span[0] < low - 1e-7 or span[1] > high + 1e-7:
            raise ValueError(f"Axial range is outside the transferred bounding box: {path}")
        traces.append({row["station_mm"]: trace_at(row, transverse, spacing, per_face) for row in data["sections"]})
    long_traces, short_traces = traces
    results, compatible = [], []
    for long_positions, names in candidates.items():
        by_station, distances = [], []
        for x, y in zip(long_positions, short_stations):
            p, q = long_traces[x], short_traces[y]
            both = np.concatenate((p.distances_to(q), q.distances_to(p)))
            distances.append(both)
            by_station.append(dict(long_station_mm=x, short_station_mm=y,
                                   p95_mm=float(np.quantile(both, .95)), max_mm=float(both.max())))
        values = np.concatenate(distances)
        passed = values.max() <= tolerance
        if passed:
            compatible.append(names[0])
        results.append(dict(name=names[0], equivalent_maps=names[1:], by_station=by_station,
                            mapped_short_ends_in_long_mm={name: mapped_ends[name] for name in names},
                            median_mm=float(np.median(values)), p95_mm=float(np.quantile(values, .95)),
                            max_mm=float(values.max()), within_tolerance=bool(passed)))
    status = "no_match" if not compatible else "unique" if len(compatible) == 1 else "ambiguous"
    report = dict(schema_version=1, kind="step_section_comparison", status=status, length_unit="mm", axis=axis,
                long_sha256=source_hashes[0], short_sha256=source_hashes[1], long_range_mm=long_range,
                short_range_mm=short_range, short_stations_mm=short_stations, section_curve_deflection_mm=deflection,
                spacing_mm=spacing, tolerance_mm=tolerance, per_face=per_face,
                transverse_frame="shared original CAD coordinates", compatible_maps=compatible, candidates=results)
    if direction is not None:
        report["section_direction"] = normal.tolist()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("long", type=Path)
    parser.add_argument("short", type=Path)
    parser.add_argument("output", type=Path)
    frame = parser.add_mutually_exclusive_group(required=True)
    frame.add_argument("--axis", choices=list("XYZ"))
    frame.add_argument("--direction", nargs=3, type=float, metavar=("DX", "DY", "DZ"))
    parser.add_argument("--long-range", nargs=2, type=float, required=True)
    parser.add_argument("--short-range", nargs=2, type=float, required=True)
    parser.add_argument("--fractions", nargs="+", type=float, default=[.02, .25, .5, .75, .98])
    parser.add_argument("--tolerance-mm", type=float, required=True)
    parser.add_argument("--spacing-mm", type=float, default=.1)
    parser.add_argument("--deflection-mm", type=float, default=.001)
    parser.add_argument("--per-face", action="store_true")
    args = parser.parse_args()
    try:
        data = compare(args.long, args.short, args.axis, args.long_range, args.short_range, args.fractions,
                       args.tolerance_mm, args.spacing_mm, args.deflection_mm, args.per_face, direction=args.direction)
        with args.output.open("x", encoding="utf-8") as out:
            out.write(json.dumps(data, indent=2, allow_nan=False) + "\n")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, str(exc) + "\n")
    return 3 if data["status"] == "no_match" else 0


if __name__ == "__main__":
    raise SystemExit(main())
