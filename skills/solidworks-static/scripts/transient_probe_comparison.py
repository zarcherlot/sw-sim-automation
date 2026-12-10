"""Recover physical-time samples and signed extrema of one structural response trace."""

import argparse
import csv
import json
from pathlib import Path

import numpy as np
from scipy.interpolate import CubicHermiteSpline

from planar_displacement import digest, require


def finite(value):
    number = float(value)
    require(np.isfinite(number), "Expected a finite scalar.")
    return number


def interval(values):
    first, last = map(finite, values)
    require(first <= last, "Interval bounds must be inclusive and ordered.")
    return first, last


def read_history(record, base):
    path = (base / record["path"]).resolve()
    fingerprint = digest(path)
    require(fingerprint == record["sha256"].lower(), "History SHA-256 differs.")
    columns = [record["time_column"], record["value_column"]]
    if "rate_column" in record:
        columns.append(record["rate_column"])
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = reader.fieldnames or []
        require(len(set(fields)) == len(fields) and len(set(columns)) == len(columns) and set(columns) <= set(fields),
                "History columns must be distinct and present.")
        values = np.array([[finite(row[column]) for column in columns] for row in reader])
    require(len(values) >= 2 and np.all(np.diff(values[:, 0]) > 0), "Accepted physical times must strictly increase.")
    return values, {"path": str(path), "sha256": fingerprint, "bytes": path.stat().st_size}


def exact_index(times, t, atol):
    index = int(np.searchsorted(times, t))
    nearby = np.arange(max(0, index - 1), min(len(times), index + 1))
    found = nearby[np.abs(times[nearby] - t) <= atol]
    require(len(found) <= 1, "A requested time matches more than one accepted state.")
    return int(found[0]) if len(found) else None


def reported_indices(times, clock, atol):
    start, end, step = map(finite, (clock["start_s"], clock["end_s"], clock["step_s"]))
    require(times[0] - atol <= start < end <= times[-1] + atol and step > atol, "Invalid reporting clock.")
    count = int(round((end - start) / step))
    require(0 < count < len(times) and abs(start + count * step - end) <= atol,
            "Reporting clock does not span whole reporting increments.")
    indices = [exact_index(times, start + i * step, atol) for i in range(count + 1)]
    require(None not in indices and len(set(indices)) == count + 1,
            "Reporting clock requests a time absent from the accepted states.")
    return np.asarray(indices)


def state(times, values, i):
    return {"accepted_row_index": int(i), "time_s": float(times[i]), "signed_value": float(values[i])}


def difference(value, reading):
    if not reading:
        return {}
    result = {}
    point = finite(reading["value"]) if "value" in reading else None
    if point is not None:
        result["from_displayed_point"] = value - point
    if "reference_reading_interval" in reading:
        lo, hi = interval(reading["reference_reading_interval"])
        if point is not None:
            require(lo <= point <= hi, "Displayed point falls outside its stated reading interval.")
        result["from_reading_interval"] = [value - hi, value - lo]
    return result


def extrema(times, values, rows, start, end, sign):
    signed = sign * values[rows]
    # Changes bracket both single samples and equal-valued plateaus.
    changes = np.flatnonzero(signed[1:] != signed[:-1]) + 1
    first, after = changes[:-1], changes[1:]
    turns = (signed[first] < signed[first-1]) & (signed[first] < signed[after])
    inside = (times[rows[first]] > start) & (times[rows[after-1]] < end)
    candidates = first[turns & inside]
    if candidates.size:
        best = candidates[np.argmin(signed[candidates])]
        return state(times, values, rows[best])
    return None


def evaluate(request, base):
    require(request["clock"] == "physical_seconds", "This command expects a clock in physical seconds.")
    history = request["history"]
    require(all(isinstance(history[k], str) and history[k].strip() for k in ("unit", "quantity")),
            "Supply the signed response quantity and value unit.")
    data, provenance = read_history(history, base)
    times, values = data[:, 0], data[:, 1]
    atol = 32 * np.finfo(float).eps * max(abs(times[0]), abs(times[-1]), float(times[-1] - times[0]))
    require(np.min(np.diff(times)) > 2 * atol, "Accepted times are too close to distinguish at this clock scale.")
    all_rows = np.arange(len(times))
    reports = reported_indices(times, request["reporting_clock"], atol) if "reporting_clock" in request else None
    spline = CubicHermiteSpline(times, values, data[:, 2], extrapolate=False) if data.shape[1] == 3 else None
    roots = spline.derivative().roots(extrapolate=False) if spline is not None else np.empty(0)
    roots = roots[np.isfinite(roots)]
    curvature = spline.derivative(2)(roots) if spline is not None else np.empty(0)
    require(request["events"], "Specify at least one physical-time event.")
    keys = set()
    readings = []
    for event in request["events"]:
        key, kind = event["key"], event["kind"]
        require(isinstance(key, str) and key.strip() and key not in keys, "Event keys must be unique and nonempty.")
        keys.add(key)
        if kind == "at_time":
            t = finite(event["time_s"])
            require(times[0] <= t <= times[-1], "Event time outside the accepted clock.")
            raw = exact_index(times, t, atol)
            measured = state(times, values, raw) if raw is not None else None
            if measured:
                estimate = None
            else:
                value = float(spline(t)) if spline is not None else float(np.interp(t, times, values))
                estimate = {"time_s": t, "signed_value": value,
                            "method": "cubic_hermite" if spline is not None else "piecewise_linear"}
            reported = measured if measured is not None and reports is not None and raw in reports else None
            when = {"requested_time_s": t}
        else:
            require(kind in ("minimum", "maximum"), f"Unknown time event kind: {kind}.")
            sign = 1 if kind == "minimum" else -1
            start, end = interval(event["window_s"])
            require(times[0] <= start < end <= times[-1], "Event window outside the accepted clock.")
            measured = extrema(times, values, all_rows, start, end, sign)
            reported = extrema(times, values, reports, start, end, sign) if reports is not None else None
            estimate = None
            if spline is not None:
                candidates = roots[(roots > start) & (roots < end) & (sign * curvature > 0)]
                if len(candidates):
                    t = candidates[np.argmin(sign * spline(candidates))]
                    estimate = {"time_s": float(t), "signed_value": float(spline(t)), "method": "cubic_hermite"}
            require(measured is not None or estimate is not None,
                    "The event window does not enclose an interior signed extremum.")
            when = {"window_s": [start, end]}
        preferred = estimate or measured
        reference = event.get("reference", {})
        readings.append({"key": key, "kind": kind, **when, "accepted": measured, "reported": reported,
                         "interpolated": estimate, "reference": reference,
                         "diagnostic_difference": {
                             "value": difference(preferred["signed_value"], reference.get("response")),
                             "time_s": difference(preferred["time_s"], reference.get("time_s")),
                         }})
    return {
        "clock": request["clock"], "value_unit": history["unit"], "quantity": history["quantity"],
        "probe": history.get("probe"), "history": provenance,
        "accepted_clock": {"count": len(times), "first_s": float(times[0]), "last_s": float(times[-1]),
                           "increment_range_s": [float(np.diff(times).min()), float(np.diff(times).max())]},
        "reporting_clock": {**request["reporting_clock"], "samples": len(reports)} if reports is not None else None,
        "events": readings,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = evaluate(json.loads(args.request.read_text(encoding="utf-8-sig")), args.request.resolve().parent)
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()


