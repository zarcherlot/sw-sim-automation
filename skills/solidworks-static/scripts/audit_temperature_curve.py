"""Audit read-only SOLIDWORKS curve-editor CWCur and load-view Celsius CSV exports."""
import argparse
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
from xml.etree import ElementTree


def checked_points(rows):
    if (len(rows) < 2 or rows[0][0] != 0 or
            any(not (math.isfinite(t) and math.isfinite(v)) for t, v in rows) or
            any(a[0] >= b[0] for a, b in zip(rows, rows[1:]))):
        raise ValueError("Curve knots must be finite, start at zero and increase strictly.")
    return rows


def multiplier_curve(payload, name):
    root = ElementTree.fromstring(payload)
    curves = [c for c in root.findall("./functioncurve") if name is None or c.get("name") == name]
    if root.tag != "curves" or len(curves) != 1:
        raise ValueError("Select exactly one named native function curve.")
    curve = curves[0]
    if not curve.get("name") or curve.get("type") != "1" or curve.get("shape") != "0":
        raise ValueError("Expected a named, linear time curve from the curve editor.")
    pairs = []
    for entry in curve:
        words = entry.get("points", "").split()
        if entry.tag != "data" or len(words) != 2:
            raise ValueError("Expected one time and multiplier per native data point.")
        pairs.append(list(map(float, words)))
    return curve.get("name"), checked_points(pairs)


def graph_curve(payload, encoding, name):
    rows = [[s.strip() for s in row] for row in csv.reader(io.StringIO(payload.decode(encoding))) if any(s.strip() for s in row)]
    if not rows or rows[0] != [name]:
        raise ValueError("Graph title and selected native curve name differ.")
    header = next((i for i, r in enumerate(rows) if len(r) == 3 and r[1].lower() == "x" and r[2].lower().startswith("y1")), None)
    if header is None:
        raise ValueError("Missing graph point/X/Y1 header.")
    preamble = [r[0] for r in rows[1:header] if len(r) == 1]
    seconds = r'\(\s*(?:s|sec|seconds?)\s*\)'
    celsius = r'\(\s*(?:Celsius|°C)\s*\)'
    if not (any(re.match(r'^X\b', line, re.I) and re.search(seconds, line, re.I) for line in preamble) and
            any(re.match(r'^Y\b', line, re.I) and re.search(celsius, line, re.I) for line in preamble) and
            re.search(celsius, rows[header][2], re.I)):
        raise ValueError("Expected graph axes in seconds and Celsius.")
    pairs = []
    for i, row in enumerate(rows[header+1:], start=1):
        if len(row) < 3 or any(row[3:]) or int(row[0]) != i:
            raise ValueError("Expected consecutive graph point indices and one temperature series.")
        pairs.append([float(row[1]), float(row[2])])
    return checked_points(pairs)


def audit(raw, graph, base_C, study_end_s, encoding="utf-8-sig", name=None):
    if not (math.isfinite(base_C) and math.isfinite(study_end_s) and study_end_s > 0):
        raise ValueError("Provide the observed finite Celsius base and positive study duration.")
    name, factors = multiplier_curve(raw, name)
    temperatures = graph_curve(graph, encoding, name)
    if [t for t, _ in factors] != [t for t, _ in temperatures]:
        raise ValueError("The native and displayed knot grids differ.")
    if factors[-1][0] < study_end_s:
        raise ValueError("Curve does not cover the study.")
    difference = [base_C*f - temp for (_, f), (_, temp) in zip(factors, temperatures)]
    if not all(map(math.isfinite, difference)):
        raise ValueError("Non-finite scaled temperature or difference.")
    worst = max(range(len(factors)), key=lambda i: abs(difference[i]))
    return {"curve_name": name, "seconds": [0, factors[-1][0]], "study_end_s": study_end_s,
            "knot_count": len(factors), "knots_after_study": sum(t > study_end_s for t, _ in factors),
            "multiplier_boundary": {"temperature_C": base_C, "time_factors": factors},
            "display_boundary": {"time_temperature_C": temperatures},
            "max_abs_scaled_minus_display_C": abs(difference[worst]), "worst_knot_s": factors[worst][0],
            "signed_difference_at_worst_C": difference[worst], "display_encoding": encoding,
            "cwcur_sha256": hashlib.sha256(raw).hexdigest(), "graph_sha256": hashlib.sha256(graph).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cwcur", type=Path)
    parser.add_argument("graph_csv", type=Path)
    parser.add_argument("--base-C", type=float, required=True)
    parser.add_argument("--study-end-s", type=float, required=True)
    parser.add_argument("--encoding", default="utf-8-sig")
    parser.add_argument("--curve-name")
    parser.add_argument("--confirm-pair", nargs=2, type=Path, metavar=("CWCUR", "GRAPH"),
                        help="Check a second read-only export of the same named curve knot by knot.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    def read_pair(raw, graph):
        result = audit(raw.read_bytes(), graph.read_bytes(), args.base_C, args.study_end_s, args.encoding, args.curve_name)
        return {**result, "cwcur": raw.resolve().as_posix(), "graph_csv": graph.resolve().as_posix()}

    inputs = [args.cwcur, args.graph_csv, *(args.confirm_pair or [])]
    if len({path.resolve() for path in [*inputs, args.output]}) != len(inputs)+1:
        parser.error("Provide distinct native exports and a separate output.")
    result = read_pair(args.cwcur, args.graph_csv)
    if args.confirm_pair:
        repeat = read_pair(*args.confirm_pair)
        if any(result[key] != repeat[key] for key in ("curve_name", "multiplier_boundary", "display_boundary")):
            raise ValueError("Repeat export differs in the curve name, native factors or displayed temperatures.")
        result["repeat_export"] = {key: repeat[key] for key in ("cwcur", "cwcur_sha256", "graph_csv", "graph_sha256")}
        result["repeat_export"]["identical_knots_and_ordinates"] = True
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
