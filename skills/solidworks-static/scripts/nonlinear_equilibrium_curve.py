"""Find sampled turning points and load or displacement crossings on an ordered equilibrium path."""
import argparse
import csv
import hashlib
import io
from itertools import groupby
import json
import math
from pathlib import Path


def analyze_path(displacements, loads, targets=(), *, displacement_targets=None, sample_clocks=None):
    """Retain the supplied sample order and optional inverse intersections.

    Setting displacement_targets also reports displacement turning points.
    An empty iterable requests only those extra turning points. An optional
    strictly increasing clock ties samples and interpolation brackets to the
    accepted history.
    """
    displacements = list(displacements)
    loads = list(loads)
    targets = list(targets)
    inverse_targets = None if displacement_targets is None else list(displacement_targets)
    clocks = None if sample_clocks is None else list(sample_clocks)
    if len(displacements) != len(loads) or len(loads) < 2:
        raise ValueError("Provide at least two paired displacement and load samples.")
    if not all(math.isfinite(value) for value in displacements + loads + targets + (inverse_targets or [])):
        raise ValueError("Displacement, load, and targets must be finite.")
    if clocks is not None:
        if len(clocks) != len(loads) or not all(math.isfinite(value) for value in clocks):
            raise ValueError("Provide one finite clock value per paired sample.")
        if any(after <= before for before, after in zip(clocks, clocks[1:])):
            raise ValueError("The accepted clock must be strictly increasing in sample order.")

    turns, crossings = _analyze_axis(displacements, loads, targets, "displacement", "load", clocks)
    result = {"sample_count": len(loads), "turning_points": turns, "target_loads": crossings}
    if inverse_targets is not None:
        turns, crossings = _analyze_axis(loads, displacements, inverse_targets, "load", "displacement", clocks)
        result["displacement_turning_points"] = turns
        result["target_displacements"] = crossings
    return result


def _analyze_axis(other_values, values, targets, other_name, axis_name, clocks):
    """Find extrema and intersections of one coordinate without sorting the path."""
    runs = []
    for value, indices in groupby(range(len(values)), key=values.__getitem__):
        indices = list(indices)
        runs.append((indices[0], indices[-1], value))

    def clock_evidence(first, last, fraction=None):
        if clocks is None:
            return {}
        left, right = clocks[first], clocks[last]
        clock = left if first == last else None
        if fraction is not None:
            clock = (1 - fraction) * left + fraction * right
        return {"clock": clock, "clock_interval": [left, right]}

    def sampled_measurement(first, last):
        locations = other_values[first:last + 1]
        return {
            "sample_indices": [first, last],
            other_name: locations[0] if first == last else None,
            f"{other_name}_interval": [min(locations), max(locations)],
            **clock_evidence(first, last),
        }

    turning_points = []
    for previous, current, following in zip(runs, runs[1:], runs[2:]):
        first, last, value = current
        before, after = previous[2], following[2]
        if value > max(before, after):
            kind = "maximum"
        elif value < min(before, after):
            kind = "minimum"
        else:
            continue
        turning_points.append({
            "kind": kind, axis_name: value, **sampled_measurement(first, last),
            "neighboring_sample_indices": [previous[1], following[0]],
        })

    by_target = []
    for target in targets:
        matches = []
        for index, (first, last, value) in enumerate(runs):
            if target == value:
                matches.append({
                    "method": "sample" if first == last else f"constant_{axis_name}_interval",
                    **sampled_measurement(first, last),
                })
            if index + 1 == len(runs):
                continue
            next_first, _, next_value = runs[index + 1]
            if min(value, next_value) < target < max(value, next_value):
                scale = max(abs(value), abs(next_value), abs(target))
                fraction = (target / scale - value / scale) / (next_value / scale - value / scale)
                left = other_values[last]
                right = other_values[next_first]
                matches.append({
                    "method": "linear_interpolation",
                    "sample_indices": [last, next_first],
                    f"bracket_{axis_name}s": [value, next_value],
                    other_name: (1 - fraction) * left + fraction * right,
                    f"{other_name}_interval": [min(left, right), max(left, right)],
                    **clock_evidence(last, next_first, fraction),
                })
        by_target.append({axis_name: target, "crossings": matches})

    return turning_points, by_target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("curve_csv", type=Path)
    parser.add_argument("output_json", type=Path)
    parser.add_argument("--displacement-column", default="displacement")
    parser.add_argument("--load-column", default="load")
    parser.add_argument("--clock-column", help="Attach the accepted, strictly increasing clock to each result.")
    parser.add_argument("--target-load", action="append", type=float, default=[])
    parser.add_argument("--target-displacement", action="append", type=float,
                        help="Find every intersection at this signed displacement.")
    parser.add_argument("--include-displacement-turns", action="store_true",
                        help="Read displacement turning points even without a displacement target.")
    parser.add_argument("--expected-curve-sha256")
    args = parser.parse_args()
    try:
        data = args.curve_csv.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if args.expected_curve_sha256 and digest != args.expected_curve_sha256.lower():
            raise ValueError("Curve SHA-256 differs from the expected input.")
        table = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
        columns = (args.displacement_column, args.load_column)
        selected_columns = columns if args.clock_column is None else (*columns, args.clock_column)
        if table.fieldnames is None or any(table.fieldnames.count(name) != 1 for name in selected_columns):
            raise ValueError("Each selected curve column must be present exactly once.")
        displacements, loads = [], []
        clocks = None if args.clock_column is None else []
        for row in table:
            displacements.append(float(row[columns[0]] or ""))
            loads.append(float(row[columns[1]] or ""))
            if clocks is not None:
                clocks.append(float(row[args.clock_column] or ""))
        inverse_targets = args.target_displacement
        if args.include_displacement_turns and inverse_targets is None:
            inverse_targets = ()
        result = analyze_path(displacements, loads, args.target_load,
                              displacement_targets=inverse_targets, sample_clocks=clocks)
        envelope = {
            "schema_version": 1,
            "curve": {"path": args.curve_csv.resolve().as_posix(), "sha256": digest,
                      "displacement_column": columns[0], "load_column": columns[1]},
            **result,
        }
        if args.clock_column is not None:
            envelope["curve"]["clock_column"] = args.clock_column
        serialized = json.dumps(envelope, allow_nan=False, indent=2)
        with args.output_json.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(serialized + "\n")
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
