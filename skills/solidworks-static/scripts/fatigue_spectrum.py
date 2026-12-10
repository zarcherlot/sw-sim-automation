"""Count finite uniaxial stress histories and evaluate Palmgren–Miner damage."""

import argparse
from bisect import bisect_right
from collections import Counter
import csv
from hashlib import sha256
import json
import math
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def finite(raw, label):
    require(type(raw) in (int, float) and math.isfinite(raw), f"Expected a finite {label}.")
    return float(raw)


def pin(path, expected):
    data = path.read_bytes()
    require(sha256(data).hexdigest() == expected.lower(), f"The approved fingerprint differs for {path.name}.")
    return data


def reversals(values):
    distinct = []
    for value in values:
        if not distinct or distinct[-1] != value:
            distinct.append(value)
    if not distinct:
        return []
    if len(distinct) == 1:
        return distinct
    internal = [
        point for previous, point, following in zip(distinct, distinct[1:], distinct[2:])
        if (previous < point > following) or (previous > point < following)
    ]
    return [distinct[0], *internal, distinct[-1]]


def count_cycles(points):
    """Count closed ranges and the remaining half cycles of a finite history."""
    stack = []
    cycles = Counter()

    def add(left, right, count):
        if left != right:
            cycles[tuple(sorted((left, right)))] += count

    for value in points:
        stack.append(value)
        while len(stack) >= 3:
            first, second, third = stack[-3:]
            if abs(third - second) < abs(second - first):
                break
            if len(stack) == 3:
                add(first, second, 0.5)
                del stack[0]
            else:
                add(first, second, 1.0)
                del stack[-3:-1]
    for left, right in zip(stack, stack[1:]):
        add(left, right, 0.5)
    return cycles


def load_stress_history(path, expected):
    table = csv.reader(pin(path, expected).decode("utf-8-sig").splitlines())
    require(next(table, None) == ["time_s", "stress_MPa"], "Expected time_s,stress_MPa in the signed history.")
    values = []
    previous = None
    for row in table:
        require(len(row) == 2, "An incomplete stress sample was found.")
        time, stress = map(float, row)
        require(math.isfinite(time) and math.isfinite(stress) and (previous is None or previous < time),
                "Stress and time must be finite with strictly increasing time.")
        values.append(stress)
        previous = time
    require(len(values) >= 2, "The signed history needs at least two samples.")
    return values


def life_interpolator(spec):
    require(spec["reference_stress_ratio"] == -1, "Supply an S–N curve for fully reversed stress.")
    require(isinstance(spec["source"], str) and spec["source"].strip(), "Identify the S–N curve's source and version.")
    points = sorted((finite(row[0], "stress amplitude"), finite(row[1], "number of cycles"))
                    for row in spec["amplitude_MPa_cycles"])
    require(len(points) >= 2 and all(a > 0 and n > 0 for a, n in points) and
            all(a < b and m > n for (a, m), (b, n) in zip(points, points[1:])),
            "The S–N table needs increasing positive amplitudes with strictly decreasing positive lives.")
    logarithmic = [math.log(a) for a, _ in points]

    def life(amplitude):
        lo, hi = points[0][0], points[-1][0]
        require(lo <= amplitude <= hi, f"Effective amplitude {amplitude:.9g} MPa is outside the approved S–N curve.")
        x = math.log(amplitude)
        i = min(len(points) - 2, bisect_right(logarithmic, x) - 1)
        f = (x - logarithmic[i]) / (logarithmic[i + 1] - logarithmic[i])
        return math.exp((1 - f) * math.log(points[i][1]) + f * math.log(points[i + 1][1]))

    return life


def calculate(history, history_digest, request, inputs_directory):
    values = load_stress_history(history, history_digest)
    source = request["history_source"]
    require(isinstance(source["description"], str) and source["description"].strip(),
            "Identify the qualified stress component and measurement region.")
    receipt = (inputs_directory / source["receipt"]).resolve()
    pin(receipt, source["sha256"])
    mode = request["mode"]
    use_goodman = request["mean_stress"]["method"] == "modified_goodman"
    require(mode in {"constant_amplitude", "variable_amplitude"} and
            request["mean_stress"]["method"] in {"fully_reversed", "modified_goodman"},
            "Expected a supported history mode and mean-stress model.")
    if use_goodman:
        strength = finite(request["mean_stress"]["ultimate_tensile_MPa"], "ultimate tensile strength")
        require(strength > 0, "Ultimate tensile strength must be positive.")
        require(max(values) < strength, "The history reaches the specified ultimate tensile strength.")
    else:
        mean_tolerance = finite(request["mean_stress"]["tolerance_MPa"], "fully reversed mean-stress tolerance")
        require(mean_tolerance >= 0, "Mean-stress tolerance must be nonnegative.")
    repeats = request["repeat_blocks"]
    require(type(repeats) is int and repeats >= 1, "Supply a positive integer number of history blocks.")
    closed_at_extremum = values[0] == values[-1] and values[0] in (min(values), max(values))
    require(repeats == 1 or closed_at_extremum,
            "For repeated blocks, start and finish at the same full-history extremum.")
    turning_points = reversals(values)
    counted = count_cycles(turning_points)
    require(mode != "constant_amplitude" or len(counted) <= 1, "The history does not define a single constant-amplitude level.")
    life = life_interpolator(request["sn_curve"])
    rows = []
    for (low, high), count in sorted(counted.items()):
        amplitude = (high - low) / 2
        mean = low + amplitude
        require(math.isfinite(amplitude) and math.isfinite(mean), "Cycle stresses exceed the numerical range.")
        if use_goodman:
            equivalent = amplitude / (1 - max(0, mean) / strength)
        else:
            require(abs(mean) <= mean_tolerance, "A cycle lies outside the fully reversed mean-stress tolerance.")
            equivalent = amplitude
        failure = life(equivalent)
        rows.append(dict(minimum_MPa=low, maximum_MPa=high, mean_MPa=mean, amplitude_MPa=amplitude,
                         equivalent_amplitude_MPa=equivalent, cycles_per_block=count,
                         cycles_to_failure=failure, block_damage=count / failure))
    block_damage = math.fsum(item["block_damage"] for item in rows)
    total = block_damage * repeats
    limit = finite(request["criterion"]["damage_limit"], "allowable damage")
    require(limit > 0 and isinstance(request["criterion"]["source"], str) and request["criterion"]["source"].strip()
            and math.isfinite(total), "The damage criterion needs a positive limit and a traceable source.")
    return dict(schema_version=1, mode=mode, cycle_counting="rainflow with finite-history residue",
                cycle_counting_reference="ASTM E1049-85(2023)", damage_model="Palmgren–Miner summation",
                history_sha256=history_digest, history_source={**source, "receipt": str(receipt)},
                sn_curve=request["sn_curve"], mean_stress=request["mean_stress"], sample_count=len(values),
                turning_point_count=len(turning_points), repeats=repeats, cycles=rows, damage_per_block=block_damage,
                damage=total, criterion=request["criterion"], passed=total <= limit)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("history", "request", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--history-sha256", required=True)
    parser.add_argument("--request-sha256", required=True)
    args = parser.parse_args()
    request = json.loads(pin(args.request, args.request_sha256))
    result = calculate(args.history, args.history_sha256, request, args.request.resolve().parent)
    result["request_sha256"] = args.request_sha256.lower()
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    raise SystemExit(0 if result["passed"] else 3)
