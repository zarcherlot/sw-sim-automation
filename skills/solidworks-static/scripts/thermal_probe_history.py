"""Read signed through-wall temperature differences from sampled probe histories."""
import argparse
from bisect import bisect_left
import csv
import hashlib
import json
import math
from pathlib import Path


def read_columns(path, columns, table_format, skip_header):
    """Read only the requested one-based columns; preserve the order of time records."""
    if any(column < 1 for column in columns):
        raise ValueError("Column numbers start at one")
    data = {column: [] for column in columns}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream) if table_format == "csv" else (line.split() for line in stream)
        for line_number, row in enumerate(rows, 1):
            if not row or not any(cell.strip() for cell in row):
                continue
            if skip_header:
                skip_header = False
                continue
            for column, values in data.items():
                try:
                    value = float(row[column - 1])
                except (IndexError, ValueError) as exc:
                    raise ValueError(f"Row {line_number}, column {column} needs a number") from exc
                if not math.isfinite(value):
                    raise ValueError(f"Nonfinite value at row {line_number}, column {column}")
                values.append(value)
    return data


def outer_sample(times, outer, requested, interpolate, celsius_offset):
    index = bisect_left(times, requested)
    if index < len(times) and times[index] == requested:
        return dict(time_s=requested, method="exact", outer_C=outer[index] - celsius_offset)
    if index == 0 or index == len(times):
        return dict(time_s=requested, method="outside_history", outer_C=None)
    left, right = times[index - 1], times[index]
    lower, upper = outer[index - 1] - celsius_offset, outer[index] - celsius_offset
    result = dict(time_s=requested, method="between_samples", outer_C=None,
                  bracket_s=[left, right], bracket_outer_C=[lower, upper])
    if interpolate:
        result.update(method="linear", outer_C=lower + (upper - lower) * (requested - left) / (right - left))
    return result


def summarize(path, time_column, pairs, unit, sample_times, table_format="csv", skip_header=False,
              interpolate=False):
    """Report extrema over all recorded rows and preserve the lookup method for each sample."""
    if unit not in ("C", "K") or table_format not in ("csv", "whitespace"):
        raise ValueError("Choose temperature unit C or K and table format csv or whitespace")
    if not pairs or len({name for name, _, _ in pairs}) != len(pairs):
        raise ValueError("Specify at least one pair and unique pair names")
    if any(len({time_column, inner, outer}) != 3 for _, inner, outer in pairs):
        raise ValueError("Time, inner and outer columns in a pair must be distinct")
    if not all(math.isfinite(t) for t in sample_times):
        raise ValueError("Sample times must be finite")
    columns = {time_column}
    for _, inner, outer in pairs:
        columns.update([inner, outer])
    data = read_columns(path, columns, table_format, skip_header)
    times = data[time_column]
    if not times or any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError("A sampled history must have strictly increasing time records")
    offset = 273.15 if unit == "K" else 0.0
    result = {}
    for name, i, j in pairs:
        inner, outer = data[i], data[j]
        differences = [a - b for a, b in zip(inner, outer)]
        low = min(range(len(times)), key=differences.__getitem__)
        high = max(range(len(times)), key=differences.__getitem__)
        result[name] = dict(inner_column=i, outer_column=j,
                            inner_range_C=[min(inner) - offset, max(inner) - offset],
                            outer_range_C=[min(outer) - offset, max(outer) - offset],
                            min_delta_K=differences[low], min_time_s=times[low],
                            max_delta_K=differences[high], max_time_s=times[high],
                            samples=[outer_sample(times, outer, t, interpolate, offset) for t in sample_times])
    with path.open("rb") as stream:
        source_hash = hashlib.sha256()
        for block in iter(lambda: stream.read(1 << 20), b""):
            source_hash.update(block)
    return dict(source_sha256=source_hash.hexdigest(), time_column=time_column, temperature_unit=unit,
                sample_count=len(times), window_s=[times[0], times[-1]], pairs=result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    parser.add_argument("--format", choices=("csv", "whitespace"), default="csv")
    parser.add_argument("--skip-header", action="store_true", help="Skip the first nonempty record")
    parser.add_argument("--time-column", type=int, default=1, help="One-based column with time in seconds")
    parser.add_argument("--pair", nargs=3, action="append", required=True, metavar=("NAME", "INNER", "OUTER"),
                        help="Pair name and one-based temperature columns, repeatable")
    parser.add_argument("--unit", choices=("C", "K"), required=True)
    parser.add_argument("--sample-s", type=float, nargs="+", default=[])
    parser.add_argument("--interpolate", action="store_true", help="Linearly estimate a bracketed off-grid sample")
    parser.add_argument("--output", type=Path, help="New JSON file; otherwise print the report")
    args = parser.parse_args()
    try:
        pairs = [(name, int(inner), int(outer)) for name, inner, outer in args.pair]
        report = summarize(args.history, args.time_column, pairs, args.unit, args.sample_s,
                           args.format, args.skip_header, args.interpolate)
        output = json.dumps(report, indent=2, allow_nan=False) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(output)
        else:
            print(output, end="")
    except (ValueError, OSError, csv.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
