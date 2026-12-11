"""Publish a timed answer from the process that owns the attempt's output files."""

import argparse
from hashlib import sha256 as hash_bytes
import json
from math import isfinite
from pathlib import Path
import re
import stat
import time
from uuid import uuid4

from benchmark_files import atomic_write, checked_file, file_lock, json_bytes, plain_node, read_record
from comparison_evidence import is_digest, require


CLOCK_NAME = "answer-clock.json"
CHECKPOINT_NAME = "checkpoint.json"


def load_clock(attempt, expected=None):
    clock, digest = read_record(checked_file(attempt, CLOCK_NAME), expected)
    started, deadline = clock["started_monotonic_ns"], clock["deadline_monotonic_ns"]
    require(clock["schema_version"] == 1 and is_digest(clock["input_manifest_sha256"])
            and type(started) is int and type(deadline) is int and 0 <= started < deadline,
            "Invalid answer clock")
    return clock, digest


def validate_answer(answer, clock):
    value = json.loads(answer.decode("utf-8-sig"))
    require(isinstance(value, dict) and value.get("task") == clock["task_id"],
            "Answer must identify this task")
    software, quantities = value.get("software"), value.get("quantities")
    require(isinstance(software, str) and software.strip() and isinstance(quantities, dict) and quantities
            and all(key.strip() and type(number) in (int, float) and isfinite(number)
                    for key, number in quantities.items()),
            "Answer needs software and a nonempty object of finite numeric quantities")
    keys = clock.get("quantity_keys")
    require(keys is None or quantities.keys() <= set(keys), "Answer contains an undeclared quantity")


def file_record(attempt, path, contents):
    return {"path": path.relative_to(attempt).as_posix(), "bytes": len(contents),
            "sha256": hash_bytes(contents).hexdigest()}


def publish_checkpoint(attempt, answer, report=None):
    """Publish one revision and commit an immutable, paired checkpoint if it is on time."""
    plain_node(attempt, stat.S_ISDIR)
    with file_lock(attempt / ".answer.lock"):
        require(not (attempt / "case-result.json").exists(), "This attempt is already sealed")
        clock, digest = load_clock(attempt)
        started, deadline = clock["started_monotonic_ns"], clock["deadline_monotonic_ns"]
        if not started <= time.monotonic_ns() < deadline:
            raise TimeoutError("Answer clock has expired or is from a different boot")
        validate_answer(answer, clock)
        if report is not None:
            report.decode("utf-8-sig")

        observed = attempt / "observed"
        observed.mkdir(exist_ok=True)
        plain_node(observed, stat.S_ISDIR)
        snapshot = observed / uuid4().hex
        snapshot.mkdir()
        record = {"schema_version": 1, "clock_sha256": digest}
        payloads = [("answer", "answer.json", answer)]
        if report is not None:
            payloads.append(("report", "report.md", report))
        for role, name, contents in payloads:
            atomic_write(attempt / name, contents)
            atomic_write(snapshot / name, contents, replace=False)
            record[role] = file_record(attempt, snapshot / name, contents)
        # Only closed files count. The receipt is installed last, so an interrupted
        # revision leaves no usable checkpoint. Readers only inspect after shutdown.
        now = time.monotonic_ns()
        if not started <= now < deadline:
            raise TimeoutError("Answer and report checkpoint did not finish before the deadline")
        record["observed_monotonic_ns"] = now
        marker = snapshot / CHECKPOINT_NAME
        contents = json_bytes(record)
        atomic_write(marker, contents, replace=False)
        return file_record(attempt, marker, contents)


def read_checkpoint(attempt, name, clock, clock_sha256):
    marker = checked_file(attempt, name)
    relative = marker.relative_to(attempt).parts
    require(len(relative) == 3 and relative[0] == "observed" and relative[2] == CHECKPOINT_NAME
            and re.fullmatch(r"[0-9a-f]{32}", relative[1]), "Expected a writer checkpoint path")
    record, digest = read_record(marker)
    now = record["observed_monotonic_ns"]
    require(record["schema_version"] == 1 and record["clock_sha256"] == clock_sha256 and type(now) is int
            and clock["started_monotonic_ns"] <= now < clock["deadline_monotonic_ns"],
            "Checkpoint is outside the approved attempt clock")
    references = {"checkpoint": {"path": name, "sha256": digest, "bytes": marker.stat().st_size}}
    for role, filename in (("answer", "answer.json"), ("report", "report.md")):
        if role == "report" and role not in record:
            continue
        path = checked_file(attempt, (marker.parent / filename).relative_to(attempt).as_posix())
        contents = path.read_bytes()
        reference = file_record(attempt, path, contents)
        require(record[role] == reference, f"Checkpoint {role} differs from its receipt")
        if role == "answer":
            validate_answer(contents, clock)
        references[role] = reference
    return now, references


def latest_checkpoint(attempt, clock, clock_sha256):
    observed = attempt / "observed"
    require(observed.exists(), "No answer checkpoint was committed")
    plain_node(observed, stat.S_ISDIR)
    checkpoints = []
    for directory in observed.iterdir():
        plain_node(directory, stat.S_ISDIR)
        marker = directory / CHECKPOINT_NAME
        if marker.exists() or marker.is_symlink():
            checkpoints.append(read_checkpoint(attempt, marker.relative_to(attempt).as_posix(), clock, clock_sha256))
    require(checkpoints, "No answer checkpoint was committed")
    return max(checkpoints, key=lambda item: item[0])[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=Path)
    parser.add_argument("--answer", required=True, type=Path, help="Draft answer JSON for this revision")
    parser.add_argument("--report", type=Path, help="Optional UTF-8 report for this same revision")
    args = parser.parse_args()
    try:
        marker = publish_checkpoint(args.attempt.absolute(), args.answer.read_bytes(),
                                    args.report.read_bytes() if args.report else None)
        print(json.dumps(marker))
    except TimeoutError as exc:
        parser.exit(124, f"{exc}\n")
    except (KeyError, OSError, TypeError, ValueError, OverflowError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
