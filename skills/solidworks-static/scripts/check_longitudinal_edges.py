"""Check continuous, axis-parallel free boundaries on a single STEP sheet."""
import argparse
from collections import Counter, defaultdict
import json
import math
from pathlib import Path

from check_shell_ends import describe, fingerprint, free_edges, read_sheet, split_boundaries


def degrees(edges):
    return Counter(vertex for edge in edges for vertex in edge["ids"])


def connected_edges(edges):
    incidence = defaultdict(list)
    for index, edge in enumerate(edges):
        for vertex in edge["ids"]:
            incidence[vertex].append(index)
    seen = set()
    for index in range(len(edges)):
        if index in seen:
            continue
        seen.add(index)
        stack, group = [index], []
        while stack:
            current = stack.pop()
            edge = edges[current]
            group.append(edge)
            for vertex in edge["ids"]:
                for neighbor in incidence[vertex]:
                    if neighbor not in seen:
                        seen.add(neighbor)
                        stack.append(neighbor)
        yield group


def check_chain(edges, terminals, dim, stations, band, point_tol, length_tol):
    connected = degrees(edges)
    tips = {vertex for vertex, degree in connected.items() if degree == 1}
    lower, upper = (tips & end for end in terminals)
    joins_ends = len(lower) == len(upper) == 1 and tips == lower | upper and max(connected.values()) <= 2

    issues = []
    if not joins_ends:
        issues.append("expected_one_chain_between_end_terminals")
    coordinates = {vertex: point for edge in edges for vertex, point in zip(edge["ids"], edge["points_mm"])}
    anchor = min(coordinates.values(), key=lambda point: point[dim])
    transverse = [i for i in range(3) if i != dim]
    segments = []
    for edge in edges:
        start, finish = sorted(p[dim] for p in edge["points_mm"])
        box = edge["bounding_box_mm"]
        offset = math.hypot(*(max(abs(box[i] - anchor[i]), abs(box[i + 3] - anchor[i])) for i in transverse))
        segments.append(dict(vertex_ids=edge["ids"], axial_interval_mm=[start, finish],
                             length_mm=edge["length_mm"], transverse_offset_bound_mm=offset))
        if offset > point_tol:
            issues.append("transverse_departure")
        if (finish <= start or abs(edge["length_mm"] - (finish - start)) > length_tol
                or start - box[dim] > point_tol or box[dim + 3] - finish > point_tol):
            issues.append("edge_is_not_axial")
    segments.sort(key=lambda row: row["axial_interval_mm"])
    intervals = [row["axial_interval_mm"] for row in segments]
    lo, hi = stations
    if abs(intervals[0][0] - lo) > band or abs(intervals[-1][1] - hi) > band:
        issues.append("chain_does_not_cover_span")
    if any(abs(end - start) > point_tol for (_, end), (start, _) in zip(intervals, intervals[1:])):
        issues.append("axial_gap_or_overlap")
    return dict(lower_terminal_ids=sorted(lower), upper_terminal_ids=sorted(upper),
                transverse_anchor_mm=[anchor[i] for i in transverse],
                total_length_mm=sum(row["length_mm"] for row in segments), segments=segments, issues=sorted(set(issues)))


def compare_boundaries(edges, axis, stations, band, point_tol, length_tol, expected_rails):
    ends, longitudinal = split_boundaries(edges, axis, stations, band)
    terminals = [{vertex for vertex, degree in degrees(end["edges"]).items() if degree == 1} for end in ends]
    descriptions = [dict(station_mm=end["station_mm"], **describe(end)) for end in ends]
    dim = "XYZ".index(axis)
    rails = [check_chain(group, terminals, dim, stations, band, point_tol, length_tol)
             for group in connected_edges(longitudinal)]

    issues = []
    if any(not end["edge_count"] for end in descriptions):
        issues.append("missing_end_boundary")
    if any(end["branch_degrees"] for end in descriptions):
        issues.append("branched_end_boundary")
    if not rails and expected_rails != 0:
        issues.append("no_longitudinal_free_edges")
    if expected_rails is not None and len(rails) != expected_rails:
        issues.append("unexpected_chain_count")
    for expected, key in zip(terminals, ("lower_terminal_ids", "upper_terminal_ids")):
        seen = [vertex for rail in rails for vertex in rail[key]]
        if len(seen) != len(expected) or set(seen) != expected:
            issues.append("unpaired_end_terminals")
    passed = not issues and all(not row["issues"] for row in rails)
    return dict(status="matched" if passed else "mismatch", ends=descriptions, rails=rails, issues=sorted(set(issues)))


def check(step, axis, stations, band, point_tol, length_tol, expected_rails=None):
    lo, hi = stations
    if not all(math.isfinite(v) and v > 0 for v in (band, point_tol, length_tol)):
        raise ValueError("Tolerances must be finite and positive")
    if not all(math.isfinite(v) for v in stations) or hi - lo <= 2 * band:
        raise ValueError("Specify ascending end stations with non-overlapping bands")
    if expected_rails is not None and expected_rails < 0:
        raise ValueError("Expected rail count must be nonnegative")
    sha256 = fingerprint(step)
    result = compare_boundaries(free_edges(read_sheet(step)), axis, stations, band, point_tol, length_tol, expected_rails)
    if fingerprint(step) != sha256:
        raise ValueError("STEP changed during boundary measurement")
    return dict(schema_version=1, kind="longitudinal_free_edge_check", step_sha256=sha256,
                axis=axis, length_unit="mm", band_mm=band, point_tolerance_mm=point_tol,
                length_tolerance_mm=length_tol, expected_rails=expected_rails, **result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--axis", choices=list("XYZ"), required=True)
    parser.add_argument("--stations-mm", nargs=2, type=float, required=True)
    parser.add_argument("--band-mm", type=float, required=True)
    parser.add_argument("--point-tol-mm", type=float, required=True)
    parser.add_argument("--length-tol-mm", type=float, required=True)
    parser.add_argument("--expected-rails", type=int)
    args = parser.parse_args()
    try:
        data = check(args.step, args.axis, args.stations_mm, args.band_mm, args.point_tol_mm,
                     args.length_tol_mm, args.expected_rails)
        with args.output.open("x", encoding="utf-8") as out:
            out.write(json.dumps(data, indent=2, allow_nan=False) + "\n")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, str(exc) + "\n")
    return 3 if data["status"] == "mismatch" else 0


if __name__ == "__main__":
    raise SystemExit(main())
