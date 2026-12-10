"""Count finite uniaxial stress histories and evaluate Palmgren–Miner damage."""

import argparse
from bisect import bisect_right
from collections import Counter
import csv
from hashlib import sha256
import json
import math
from pathlib import Path
import string


SIGNED_COMPONENTS = {"SX", "SY", "SZ", "TXY", "TXZ", "TYZ"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def finite(raw, label):
    require(type(raw) in (int, float) and math.isfinite(raw), f"Expected a finite {label}.")
    return float(raw)


def pin(path, expected):
    data = path.read_bytes()
    require(isinstance(expected, str) and sha256(data).hexdigest() == expected.lower(),
            f"The approved fingerprint differs for {path.name}.")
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


def load_series(data, column):
    table = csv.reader(data.decode("utf-8-sig").splitlines())
    require(next(table, None) == ["time_s", column], f"Expected time_s,{column} in the history.")
    samples = []
    for row in table:
        require(len(row) == 2, "An incomplete history sample was found.")
        time, value = map(float, row)
        require(math.isfinite(time) and math.isfinite(value) and (not samples or samples[-1][0] < time),
                "The history needs finite values and strictly increasing time.")
        samples.append((time, value))
    require(len(samples) >= 2, "The history needs at least two samples.")
    return samples


def read_reference_region(data, component, bounds):
    column = f"{component}_MPa"
    table = csv.DictReader(data.decode("utf-8-sig").splitlines())
    names = table.fieldnames or []
    require({"node", "x_m", "y_m", "z_m", column} <= set(names) and len(names) == len(set(names)),
            "The reference field must include node coordinates and the approved signed stress component.")
    nodes = set()
    selected = []
    for row in table:
        require(None not in row and all(value is not None for value in row.values()), "An incomplete reference field row was found.")
        node = int(row["node"])
        require(node > 0 and node not in nodes, "The reference field contains duplicate or invalid node IDs.")
        nodes.add(node)
        coordinates = {axis: float(row[f"{axis.lower()}_m"]) for axis in "XYZ"}
        stress = float(row[column])
        require(all(map(math.isfinite, coordinates.values())) and math.isfinite(stress),
                "The reference field contains nonfinite samples.")
        if all(lo <= coordinates[axis] <= hi for axis, (lo, hi) in bounds.items()):
            selected.append(stress)
    require(selected, "The approved region has no nodes in the reference field.")
    return selected


def check_proportional_history(samples, receipt_path, receipt, component, region):
    require(region.get("frame") == "model_global" and isinstance(region.get("bounds_m"), dict),
            "Proportional reconstruction requires a model-global nodal region.")
    bounds = region["bounds_m"]
    require(bounds and set(bounds) <= set("XYZ"), "Specify coordinate bounds on at least one global axis.")
    limits = {axis: tuple(finite(value, f"{axis} region bound") for value in pair) for axis, pair in bounds.items()}
    require(all(len(pair) == 2 and pair[0] <= pair[1] for pair in limits.values()), "Invalid measured region bounds.")
    reconstruction = receipt["proportional"]
    reference = finite(reconstruction["reference_stress_MPa"], "signed reference stress")
    tolerance = finite(reconstruction["field_tolerance_MPa"], "signed field tolerance")
    require(0 <= tolerance < abs(reference), "The signed reference must resolve its sign within the field tolerance.")
    for label, factor in (("positive_field", 1), ("negative_field", -1)):
        field = reconstruction[label]
        data = pin(receipt_path.parent / field["path"], field["sha256"])
        regional_stress = read_reference_region(data, component, limits)
        require(all(abs(value - reference * factor) <= tolerance for value in regional_stress),
                f"The {label} signed stress does not verify the proportional reference in the approved region.")
    load = reconstruction["load_history"]
    factors = load_series(pin(receipt_path.parent / load["path"], load["sha256"]), "load_factor")
    require(len(samples) == len(factors) and all(time == load_time and
            math.isclose(stress, reference * factor, rel_tol=1e-12, abs_tol=1e-12)
            for (time, stress), (load_time, factor) in zip(samples, factors)),
            "The signed history does not match the approved proportional load factors and sample times.")
    return {key: reconstruction[key]["sha256"] for key in ("positive_field", "negative_field", "load_history")}


def qualified_history(history, history_digest, source, inputs_directory):
    require(isinstance(source["description"], str) and source["description"].strip(),
            "Identify the qualified stress component and measurement region.")
    path = (inputs_directory / source["receipt"]).resolve()
    receipt = json.loads(pin(path, source["sha256"]))
    require(receipt.get("schema_version") == 1 and receipt.get("physical_checks_passed") is True,
            "The stress history source has not passed physical verification.")
    require(receipt.get("history_sha256") == history_digest.lower(),
            "The stress history does not match its source receipt.")
    component, region, geometry = source["stress_component"], source["region"], source["geometry_sha256"]
    require(component in SIGNED_COMPONENTS and isinstance(region, dict) and region and
            isinstance(geometry, str) and len(geometry) == 64 and all(c in string.hexdigits for c in geometry),
            "Approve a signed stress component, measured region and geometry SHA-256.")
    require((receipt.get("stress_component"), receipt.get("region"), receipt.get("geometry_sha256")) ==
            (component, region, geometry), "The source receipt differs from the approved geometry, signed component or region.")
    samples = load_series(pin(history, history_digest), "stress_MPa")
    method = receipt.get("method")
    evidence = {**source, "receipt": str(path), "method": method, "physical_checks_passed": True}
    if method == "proportional_linear_elastic":
        evidence["proportional_sha256"] = check_proportional_history(samples, path, receipt, component, region)
    else:
        require(method == "direct_signed_history", "Expected a qualified direct or proportional signed stress source.")
    return [value for _, value in samples], evidence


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
    values, evidence = qualified_history(history, history_digest, request["history_source"], inputs_directory)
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
                history_sha256=history_digest.lower(), history_source=evidence,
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
