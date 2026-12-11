"""Advance a SOLIDWORKS benchmark ledger and verify its file handoffs."""

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import stat
import sys
from tempfile import NamedTemporaryFile
import time

from answer_checkpoint import CLOCK_NAME, latest_checkpoint, load_clock, read_checkpoint
from benchmark_files import (
    atomic_write, checked_file, file_lock, json_bytes, plain_node, portable_path, read_record, sha256,
)
from comparison_evidence import is_digest, require, validate_comparison


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return read_record(path)[0]


def local_path(root, path):
    resolved = (root / path).resolve(strict=True)
    require(resolved.is_relative_to(root), f"File is outside {root}: {path}")
    return resolved


def pinned_json(root, path, expected):
    resolved = local_path(root, path)
    return resolved, read_record(resolved, expected)[0]


@contextmanager
def edit_ledger(path):
    with file_lock(path.with_name(".batch.lock")):
        ledger = read_json(path)
        yield ledger
        atomic_write(path, json_bytes(ledger))


NEXT = {
    "prepared": "dispatch",
    "dispatching": "reconcile_dispatch",
    "running": "wait_or_verify",
    "verified": "dispatch_review",
    "review_dispatching": "reconcile_review",
    "reviewing": "wait_review",
    "review_complete": "record_review_results",
    "scored": "consolidate",
    "blocked": "consolidate",
}


def next_action(ledger):
    require(ledger.get("schema_version") == 1, "Unsupported batch.json schema version")
    cases = ledger["cases"]
    require(isinstance(cases, list) and cases, "Batch must contain at least one case")
    require(len({case["task_id"] for case in cases}) == len(cases), "Duplicate task IDs in batch")
    for case in cases:
        stage = case["stage"]
        if stage == "consolidated":
            review = case.get("consolidation") or {}
            require("code" in review and "skill" in review, "Consolidated case lacks both decisions")
            continue
        require(stage in NEXT, f"Unknown stage: {stage}")
        action = "await_session" if stage == "dispatching" and case.get("client_thread_id") else NEXT[stage]
        response = {"action": action, "task_id": case["task_id"], "stage": stage}
        for key in ("attempt", "title", "thread_id", "host_id", "client_thread_id",
                    "attempt_directory", "retry_adapter", "blind_turn_id", "review", "answer_clock_sha256"):
            if key in case:
                response[key] = case[key]
        return response
    return {"action": "complete"}


def find_case(ledger, task_id):
    matches = [case for case in ledger["cases"] if case["task_id"] == task_id]
    require(len(matches) == 1, f"Expected one case for {task_id}")
    return matches[0]


def walk_file_references(value):
    if isinstance(value, list):
        for item in value:
            yield from walk_file_references(item)
    elif isinstance(value, dict):
        if "path" in value and "sha256" in value:
            yield value
        else:
            for item in value.values():
                yield from walk_file_references(item)


def plain_directory(root, name):
    # Keep each component visible to lstat, including junctions within the ledger root.
    directory = root
    for part in Path(os.path.abspath(root / name)).relative_to(root).parts:
        directory /= part
        plain_node(directory, stat.S_ISDIR)
    return directory


def check_input_inventory(inputs, files, allowed):
    require(isinstance(allowed, list) and allowed, "List the approved input paths in the ledger")
    names = [portable_path(name).as_posix() for name in allowed]
    expected = set(names)
    require(len({name.casefold() for name in names}) == len(names)
            and "input-manifest.json" not in {name.casefold() for name in names},
            "Duplicate approved path or reserved input manifest name")
    manifest_paths = [portable_path(item["path"]).as_posix() for item in files]
    require(len(manifest_paths) == len(expected) and set(manifest_paths) == expected,
            "Input manifest differs from the approved path list")
    expected.add("input-manifest.json")
    directories = {parent.as_posix() for name in expected for parent in portable_path(name).parents if parent.parts}
    pending = [inputs]
    seen = set()
    while pending:
        for path in pending.pop().iterdir():
            name = path.relative_to(inputs).as_posix()
            if name in directories:
                plain_node(path, stat.S_ISDIR)
                pending.append(path)
            else:
                require(name in expected, f"Unapproved path in input snapshot: {name}")
                plain_node(path, stat.S_ISREG)
                seen.add(name)
    require(seen == expected, f"Missing approved input paths: {sorted(expected - seen)}")


def check_inputs(root, case):
    strict = "allowed_input_paths" in case
    directory = plain_directory if strict else local_path
    file_path = checked_file if strict else local_path
    inputs = directory(root, case["input_directory"])
    manifest, _ = read_record(file_path(inputs, "input-manifest.json"), case["input_manifest_sha256"])
    require(manifest["task_id"] == case["task_id"] and isinstance(manifest["files"], list)
            and manifest["files"], "Invalid input manifest")
    if strict:
        require(is_digest(case["input_manifest_sha256"]), "Expected a pinned input manifest digest")
        require(all(isinstance(item, dict) and type(item.get("bytes")) is int
                    and item["bytes"] >= 0 and is_digest(item.get("sha256")) for item in manifest["files"]),
                "Approved input entries need a byte length and SHA-256")
        check_input_inventory(inputs, manifest["files"], case["allowed_input_paths"])
    for item in manifest["files"]:
        path = file_path(inputs, item["path"])
        require(path.stat().st_size == item["bytes"] and sha256(path) == item["sha256"].lower(),
                f"Approved input differs: {path}")
    return manifest["files"]


def answer_clock_policy(case):
    seconds = case["answer_timeout_s"]
    require(type(seconds) in (int, float) and math.isfinite(seconds) and seconds >= 1e-9,
            "Answer timeout must be a positive number of seconds")
    require(is_digest(case["input_manifest_sha256"]), "Expected a pinned input manifest digest")
    timeout = int(seconds * 1_000_000_000)
    units = case.get("answer_units")
    if units is not None:
        require(isinstance(units, dict) and units and all(key.strip() for key in units),
                "Expected a map of answer quantity names to units")
    policy = {"task_id": case["task_id"], "attempt": case["attempt"],
              "input_manifest_sha256": case["input_manifest_sha256"], "quantity_keys": sorted(units) if units else None}
    return policy, timeout


def checked_answer_clock(attempt, case, expected):
    policy, timeout = answer_clock_policy(case)
    clock, digest = load_clock(attempt, expected)
    require(all(clock[key] == value for key, value in policy.items())
            and clock["deadline_monotonic_ns"] - clock["started_monotonic_ns"] == timeout,
            "Answer clock belongs to a different attempt or policy")
    return clock, digest


def start_answer_clock(args, ledger, case, root):
    require(case["stage"] == "running" and "answer_timeout_s" in case,
            "Start the answer clock for the current dispatched timed case")
    check_inputs(root, case)
    attempt = plain_directory(root, case["attempt_directory"])
    path = attempt / CLOCK_NAME
    expected = case.get("answer_clock_sha256")
    if expected is None and not path.exists():
        policy, timeout = answer_clock_policy(case)
        start = time.monotonic_ns()
        clock = policy | {"schema_version": 1, "started_utc": timestamp(), "started_monotonic_ns": start,
                          "deadline_monotonic_ns": start + timeout}
        atomic_write(path, json_bytes(clock), replace=False)
    _, digest = checked_answer_clock(attempt, case, expected)
    case["answer_clock_sha256"] = digest


def timed_answer_references(attempt, case, terminal_name, checkpoint_name=None):
    expected = case.get("answer_clock_sha256")
    require(is_digest(expected), "Start the answer clock before sealing a timed run")
    clock, digest = checked_answer_clock(attempt, case, expected)
    terminal_path = checked_file(attempt, terminal_name)
    terminal, terminal_sha256 = read_record(terminal_path)
    turn = terminal.get("blind_turn_id")
    require(terminal.get("schema_version") == 1 and terminal.get("task_id") == case["task_id"]
            and terminal.get("attempt") == case["attempt"] and terminal.get("case_thread_id") == case["thread_id"]
            and terminal.get("clock_sha256") == digest and terminal.get("process_tree_stopped") is True
            and terminal.get("status") in ("complete", "timed_out", "blocked")
            and isinstance(turn, str) and turn.strip(),
            "The coordinator must confirm the terminal blind turn and stopped process tree")
    if checkpoint_name is None:
        references = latest_checkpoint(attempt, clock, digest)
    else:
        _, references = read_checkpoint(attempt, checkpoint_name, clock, digest)
    references.update(clock={"path": CLOCK_NAME, "sha256": digest},
                      terminal={"path": terminal_name, "sha256": terminal_sha256})
    return references, turn


def check_reference(base, item):
    path = local_path(base, item["path"])
    require(sha256(path) == item["sha256"].lower() and
            ("bytes" not in item or path.stat().st_size == item["bytes"]),
            f"Handoff artifact differs: {path}")
    return path


def frozen_skill(root, versions):
    require(all(key in versions for key in ("static_frozen_path", "static_manifest_path", "static_manifest_sha256")),
            "The selected batch ledger does not declare the frozen static skill and manifest")
    frozen = local_path(root, versions["static_frozen_path"])
    manifest = local_path(root, versions["static_manifest_path"])
    registered, _ = read_record(manifest, versions["static_manifest_sha256"])
    files = {entry["path"]: entry for entry in registered["files"]}
    return frozen, manifest, files


def check_toolchain(root, versions, toolchain):
    manifest_reference = toolchain.get("frozen_manifest")
    skill_references = toolchain.get("frozen_skill", [])
    if isinstance(skill_references, dict):
        skill_references = [skill_references]
    require(isinstance(skill_references, list), "Expected a frozen skill file reference or list")
    if manifest_reference or skill_references:
        frozen, manifest, files = frozen_skill(root, versions)
        if manifest_reference:
            require(check_reference(manifest.parent, manifest_reference) == manifest,
                    "Handoff froze a different runtime manifest")
        for item in skill_references:
            require(isinstance(item, dict) and item.get("root", "frozen_skill") == "frozen_skill",
                    "Invalid root for a frozen skill file")
            record = {key: value for key, value in item.items() if key != "root"}
            registered_file = files.get(record["path"])
            if registered_file is not None:
                record.setdefault("bytes", registered_file["bytes"])
            require(registered_file == record, f"Handoff runtime file differs: {record['path']}")
            check_reference(frozen, registered_file)
    inspector = toolchain.get("approved_inspector")
    if inspector:
        path = local_path(root.parent, versions["approved_inspector"]["path"])
        require(path.name == inspector["path"] and versions["approved_inspector"]["sha256"] == inspector["sha256"],
                "Handoff used another independent inspector")
        check_reference(path.parent, inspector)
    return len(skill_references) + bool(manifest_reference) + bool(inspector)


def check_handoff(root, ledger, case, result_path, expected_sha256):
    input_files = check_inputs(root, case)
    directory = plain_directory if "answer_timeout_s" in case else local_path
    attempt = directory(root, case["attempt_directory"])
    result, handoff = pinned_json(attempt, result_path, expected_sha256)
    require(handoff.get("schema_version", 1) == 1, "Unsupported case-result.json schema version")
    require(handoff["task_id"] == case["task_id"] and handoff["status"] == "sealed"
            and handoff["input_manifest_sha256"].lower() == case["input_manifest_sha256"].lower(),
            "Handoff does not bind the approved input or a sealed result")
    timed_turn = None
    if "answer_timeout_s" in case:
        timed = handoff.get("timed_answer")
        require(isinstance(timed, dict), "Timed handoff needs the selected writer checkpoint")
        references, timed_turn = timed_answer_references(attempt, case, timed["terminal"]["path"],
                                                         timed["checkpoint"]["path"])
        require(timed == references, "Timed handoff differs from the selected checkpoint")
    input_lists = ("input_files", "approved_input_files", "input_snapshot_files")
    for key in input_lists:
        if key in handoff:
            require(handoff[key] == input_files, "Handoff input files differ from the approved manifest")
    artifacts = {key: value for key, value in handoff.items() if key not in input_lists}
    verified_tools = 0
    toolchain = artifacts.get("toolchain")
    external_tools = ("frozen_manifest", "frozen_skill", "approved_inspector")
    versions = ledger.get("skill_versions", {})
    if isinstance(toolchain, dict) and any(key in toolchain for key in external_tools):
        verified_tools = check_toolchain(root, versions, toolchain)
        artifacts["toolchain"] = {key: value for key, value in toolchain.items() if key not in external_tools}
    inputs = local_path(root, case["input_directory"])
    manifest = artifacts.get("input_manifest")
    verified_input_manifest = 0
    if isinstance(manifest, dict) and "path" in manifest and "sha256" in manifest:
        if (attempt / manifest["path"]).resolve() == inputs / "input-manifest.json":
            require(manifest["sha256"].lower() == case["input_manifest_sha256"].lower(),
                    "Handoff reference was not approved as input")
            check_reference(inputs, manifest | {"path": "input-manifest.json"})
            del artifacts["input_manifest"]
            verified_input_manifest = 1
    refs = list(walk_file_references(artifacts))
    approved = {item["path"]: item["sha256"].lower() for item in input_files}
    approved["input-manifest.json"] = case["input_manifest_sha256"].lower()
    runtime_roots = case.get("approved_dependency_roots", {})
    frozen = None
    frozen_files = {}
    verified_attempt = 0
    for item in refs:
        reference_root = item.get("root")
        if reference_root == "approved_input":
            require(approved.get(item["path"]) == item["sha256"].lower(), "Handoff reference was not approved as input")
            check_reference(inputs, item)
        elif reference_root == "frozen_skill":
            if frozen is None:
                frozen, _, frozen_files = frozen_skill(root, versions)
            entry = frozen_files.get(item["path"])
            require(entry and entry["sha256"].lower() == item["sha256"].lower()
                    and ("bytes" not in item or item["bytes"] == entry["bytes"]),
                    f"Dependency was not recorded in the frozen skill manifest: {item['path']}")
            check_reference(frozen, entry)
        elif reference_root in runtime_roots:
            registered = runtime_roots[reference_root]
            require(registered["files"].get(item["path"]) == item["sha256"].lower(),
                    f"Dependency was not pinned for this case: {item['path']}")
            check_reference(local_path(root.parent, registered["directory"]), item)
        else:
            check_reference(attempt, item)
            verified_attempt += 1
    require(verified_attempt, "Sealed handoff has no fingerprinted artifacts")
    receipt = {"path": result.as_posix(), "sha256": expected_sha256.lower(),
               "verified_files": len(refs) + verified_tools + verified_input_manifest}
    if timed_turn is not None:
        receipt["blind_turn_id"] = timed_turn
    return receipt


def artifact_record(base, name):
    path = local_path(base, name)
    require(path.is_file(), f"Handoff artifact is not a file: {path}")
    return {"path": path.relative_to(base).as_posix(), "bytes": path.stat().st_size, "sha256": sha256(path)}


def seal_handoff(root, ledger, case, draft_path, *, retry_directory=None, terminal_receipt=None):
    timed = "answer_timeout_s" in case
    require(timed == (terminal_receipt is not None), "Provide --terminal-receipt for a timed case")
    require(not timed or (case["stage"] == "running" and retry_directory is None),
            "Seal the current timed blind attempt after shutdown")
    attempt = (plain_directory if timed else local_path)(root, case["attempt_directory"])
    if retry_directory is not None:
        retry = local_path(attempt, retry_directory)
        require(retry.is_dir() and retry != attempt, "Choose a fresh subdirectory of the current attempt for the retry")
        attempt = retry
        case = case | {"attempt_directory": attempt.as_posix()}
    with file_lock(attempt / ".answer.lock") if timed else nullcontext():
        return seal_attempt(root, ledger, case, attempt, draft_path, terminal_receipt)


def seal_attempt(root, ledger, case, attempt, draft_path, terminal_receipt):
    result = attempt / "case-result.json"
    require(not result.exists(), f"Handoff already exists: {result}")
    draft = read_json(local_path(attempt, draft_path))
    require(set(draft) <= {"scope", "primary_results", "artifacts", "frozen_skill", "approved_dependencies"},
            "Use artifact paths, frozen skill paths and approved dependency paths in the seal draft")
    timed_answer = None
    if terminal_receipt is not None:
        timed_answer, _ = timed_answer_references(attempt, case, terminal_receipt)
        require("primary_results" not in draft, "Timed primary results come from the writer checkpoint")
    names = draft.get("artifacts", [])
    require(isinstance(names, list) and (names or timed_answer), "List at least one attempt artifact")
    artifacts = [artifact_record(attempt, checked_file(attempt, name) if timed_answer else name) for name in names]
    require(len({item["path"] for item in artifacts}) == len(artifacts), "Duplicate attempt artifact")
    inputs = local_path(root, case["input_directory"])
    input_manifest = artifact_record(inputs, "input-manifest.json") | {"root": "approved_input"}
    input_files = check_inputs(root, case)
    versions = ledger.get("skill_versions", {})
    skill_paths = draft.get("frozen_skill", [])
    require(isinstance(skill_paths, list), "List frozen skill files by manifest path")
    toolchain = {}
    if skill_paths or "static_manifest_path" in versions:
        _, manifest, files = frozen_skill(root, versions)
        require(all(name in files for name in skill_paths), "Frozen skill file was not recorded in the batch manifest")
        toolchain.update(frozen_manifest=artifact_record(manifest.parent, manifest.name),
                         frozen_skill=[files[name] | {"root": "frozen_skill"} for name in skill_paths])
    dependencies = draft.get("approved_dependencies", {})
    require(isinstance(dependencies, dict), "Group approved dependency paths by ledger root")
    runtime_roots = case.get("approved_dependency_roots", {})
    registered = []
    for label, names in dependencies.items():
        require(label in runtime_roots and label not in {"frozen_skill", "approved_input"},
                f"Unknown approved dependency root: {label}")
        require(isinstance(names, list), f"List approved dependencies for {label}")
        pinned = runtime_roots[label]["files"]
        require(all(name in pinned for name in names), f"Dependency was not pinned for this case: {label}")
        base = local_path(root.parent, runtime_roots[label]["directory"])
        for name in names:
            path = local_path(base, name)
            registered.append({"root": label, "path": name, "bytes": path.stat().st_size, "sha256": pinned[name]})
    if registered:
        toolchain["approved_dependencies"] = registered
    handoff = {key: draft[key] for key in ("scope", "primary_results") if key in draft}
    handoff.update(schema_version=1, task_id=case["task_id"], status="sealed", sealed_utc=timestamp(),
                   input_manifest_sha256=input_manifest["sha256"], input_manifest=input_manifest,
                   input_files=input_files, toolchain=toolchain, artifacts=artifacts)
    if timed_answer:
        handoff["timed_answer"] = timed_answer

    pending = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=attempt,
                                prefix=".handoff-", suffix=".tmp", delete=False) as stream:
            pending = Path(stream.name)
            json.dump(handoff, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        digest = sha256(pending)
        checked = check_handoff(root, ledger, case, pending, digest)
        os.link(pending, result)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return checked | {"path": result.as_posix()}


def begin_dispatch(args, ledger, case, root):
    require(case["stage"] == "prepared", "Case is already dispatched. Use next to recover it.")
    require(case.get("title") and case.get("attempt"), "Record a unique title and attempt before dispatch")
    require(all(row is case or row.get("title") != case["title"] for row in ledger["cases"]),
            "Dispatch title is already assigned to another case")
    check_inputs(root, case)
    case.update(stage="dispatching", dispatch_recorded_utc=timestamp())


def record_thread(args, ledger, case, root):
    require(case["stage"] == "dispatching", "Case has no pending dispatch")
    if args.client_thread_id:
        require(not case.get("client_thread_id") or case["client_thread_id"] == args.client_thread_id,
                "Different pending session already recorded")
        case["client_thread_id"] = args.client_thread_id
        return
    require(args.host_id and args.thread_id, "Provide the ready session ID and host")
    require(all(row.get("thread_id") != args.thread_id and all(
                    prior.get("thread_id") != args.thread_id for prior in row.get("blind_attempts", ()))
                for row in ledger["cases"]),
            "Session is already assigned to this batch")
    case.update(stage="running", thread_id=args.thread_id, host_id=args.host_id, launched_utc=timestamp())


def retry_blind(args, ledger, case, root):
    require(case["stage"] == "running" and case["thread_id"] == args.thread_id,
            "A new blind attempt requires the current unverified case session")
    require(args.turn_id.strip() and args.reason.strip(), "Record the terminal turn and observed reason")
    check_inputs(root, case)
    case_root = local_path(root, case["input_directory"]).parent
    previous = local_path(root, case["attempt_directory"])
    require(previous != case_root and previous.is_relative_to(case_root),
            f"The current attempt is outside the case directory: {previous}")
    number = case["attempt"] + 1
    attempt = case_root / f"attempt-{number:02d}"
    require(not attempt.exists(), f"The new attempt directory is already in use: {attempt}")
    history = case.setdefault("blind_attempts", [])
    require(all(item["terminal_turn_id"] != args.turn_id for item in history),
            "The terminal blind turn was already recorded")
    recovery = None
    if args.adapter:
        path = local_path(root, args.adapter)
        recovery = {"path": path.as_posix(), "sha256": sha256(path)}
    fields = ("attempt", "title", "thread_id", "host_id", "client_thread_id", "attempt_directory",
              "dispatch_recorded_utc", "launched_utc", "retry_adapter", "retry_results", "answer_clock_sha256")
    archived = {field: case.pop(field) for field in fields if field in case}
    history.append(archived | {"attempt_directory": previous.as_posix(), "terminal_turn_id": args.turn_id,
                               "reason": args.reason, "recorded_utc": timestamp()})
    case.update(stage="prepared", attempt=number, attempt_directory=attempt.as_posix(),
                title=f"{ledger.get('batch_id', 'batch')} | {case['task_id']} | {number:02d}")
    if recovery:
        case["retry_adapter"] = recovery


def record_retry_result(args, ledger, case, root):
    require("answer_timeout_s" not in case, "Timed checkpoints stay in the active attempt directory")
    require(case["stage"] == "running", "A retry result requires a dispatched blind run")
    require(args.thread_id == case["thread_id"] and args.reason.strip(),
            "Record the retry in the case's session with an observed reason")
    attempt = local_path(root, case["attempt_directory"])
    result = local_path(attempt, args.result)
    require(result.name == "case-result.json" and result.parent != attempt,
            "A retry result must be in a fresh subdirectory of the current attempt")
    recovered = case | {"attempt_directory": result.parent.as_posix()}
    receipt = check_handoff(root, ledger, recovered, result, args.sha256)
    case.setdefault("retry_results", []).append(receipt | {"previous_attempt_directory": attempt.as_posix(),
                "reason": args.reason, "recorded_utc": timestamp()})
    case["attempt_directory"] = recovered["attempt_directory"]


def record_verification(args, ledger, case, root):
    require(case["stage"] == "running", "Independent verification expects a dispatched case")
    receipt_path = local_path(root, args.receipt)
    receipt, digest = read_record(receipt_path)
    require(receipt["task_id"] == case["task_id"] and receipt["case_thread_id"] == case["thread_id"]
            and receipt["inputs_verified"] is True and receipt["native_reopen_verified"] is True,
            "Independent verification lacks native or input proof for this case session")
    handoff = check_handoff(root, ledger, case, receipt["case_result"], receipt["case_result_sha256"])
    case.update(stage="verified", verified_utc=timestamp(), case_result=handoff["path"],
                case_result_sha256=handoff["sha256"], verification=receipt_path.as_posix(),
                verification_sha256=digest)
    if "blind_turn_id" in handoff:
        case["blind_turn_id"] = handoff["blind_turn_id"]


def begin_review(args, ledger, case, root):
    require(case["stage"] == "verified", "Review dispatch requires independent verification")
    require(args.thread_id == case["thread_id"], "Send the review to this case's simulation session")
    require(args.blind_turn_id and case.get("blind_turn_id", args.blind_turn_id) == args.blind_turn_id,
            "Record the completed blind-solve turn")
    require(case.get("title"), "The simulation session needs its recorded dispatch title")
    pinned_json(root, case["verification"], case["verification_sha256"])
    attempt = len(case.get("review_history", [])) + 1
    review = {"attempt": attempt, "key": f"{case['title']} | review {attempt:02d}",
              "dispatch_recorded_utc": timestamp()}
    case.update(stage="review_dispatching", blind_turn_id=args.blind_turn_id, review=review)


def record_review(args, ledger, case, root):
    require(case["stage"] == "review_dispatching", "No pending review dispatch")
    require(args.thread_id == case["thread_id"], "Review turn belongs to the wrong session")
    previous = [row.get("turn_id") for row in case.get("review_history", [])]
    require(args.turn_id and args.turn_id != case["blind_turn_id"] and args.turn_id not in previous,
            "Review needs a fresh turn in the same simulation session")
    case["review"].update(turn_id=args.turn_id, started_utc=timestamp())
    case["stage"] = "reviewing"


def finish_review(args, ledger, case, root):
    require(case["stage"] == "reviewing", "No active review to finish")
    require(args.thread_id == case["thread_id"] and args.turn_id == case["review"]["turn_id"],
            "Completed review does not match the dispatched turn")
    case["review"]["completed_utc"] = timestamp()
    case["stage"] = "review_complete"


def retry_review(args, ledger, case, root):
    require(case["stage"] in ("review_dispatching", "reviewing", "review_complete"),
            "No review to retry")
    review = case["review"]
    require(args.thread_id == case["thread_id"] and args.turn_id == review.get("turn_id") and args.reason.strip(),
            "Record the observed terminal turn or failed delivery and retry reason")
    case.setdefault("review_history", []).append(dict(review, retry_reason=args.reason, retired_utc=timestamp()))
    del case["review"]
    case["stage"] = "verified"


def validate_score(root, case, verification, proof, score):
    require(score["task_id"] == proof["task_id"] == case["task_id"]
            and proof["native_reopen_verified"] is True and proof["inputs_verified"] is True
            and is_digest(case["verification_sha256"]) and is_digest(score.get("independent_verification_sha256"))
            and local_path(root, score["independent_verification"]) == verification
            and score["independent_verification_sha256"].lower() == case["verification_sha256"].lower(),
            "Score does not refer to this case's independent verification")
    if case.get("review"):
        require(score.get("review_key") == case["review"]["key"], "Score belongs to a different review")
    require("thread_id" not in case or proof.get("case_thread_id") == case["thread_id"],
            "Independent verification belongs to another case session")

    seal_hash = proof.get("case_result_sha256")
    require(is_digest(seal_hash), "Independent verification lacks a sealed case result SHA-256")
    sealed, seal = pinned_json(root, proof["case_result"], seal_hash)
    manifest = seal.get("input_manifest_sha256")
    require(seal["task_id"] == case["task_id"] and seal["status"] == "sealed" and is_digest(manifest),
            "Independent verification names another sealed case result")
    for record in (case, proof):
        if "input_manifest_sha256" in record:
            require(is_digest(record["input_manifest_sha256"]) and record["input_manifest_sha256"].lower() == manifest.lower(),
                    "Independent verification names a different approved input manifest")
    for record in (case, score):
        if "case_result" in record:
            reference = record["case_result"]
            if isinstance(reference, dict):
                require(is_digest(reference.get("sha256")) and reference["sha256"].lower() == seal_hash.lower(),
                        "Comparison or ledger names a different sealed case result")
                reference = reference["path"]
            require(local_path(root, reference) == sealed, "Comparison or ledger names a different sealed case result")
        if "case_result_sha256" in record:
            digest = record["case_result_sha256"]
            require(is_digest(digest) and digest.lower() == seal_hash.lower(),
                    "Comparison or ledger names a different sealed case result")
    return validate_comparison(score, proof)


def checked_score(root, case, comparison_path, expected=None):
    verification, proof = pinned_json(root, case["verification"], case["verification_sha256"])
    path = local_path(root, comparison_path)
    score, digest = read_record(path, expected)
    status, _ = validate_score(root, case, verification, proof, score)
    return path, digest, status


def record_score(args, ledger, case, root):
    require(case["stage"] == "review_complete", "Score requires the completed review turn")
    path, digest, status = checked_score(root, case, args.comparison)
    case.update(stage="scored", scored_utc=timestamp(), score=status,
                comparison=path.as_posix(), comparison_sha256=digest)


def record_blocked(args, ledger, case, root):
    require(case["stage"] in ("prepared", "dispatching", "running", "verified",
                              "review_dispatching", "reviewing", "review_complete"),
            "Blocking reason must apply to an unfinished case")
    require(args.reason.strip(), "Provide a concrete blocking reason")
    case.update(stage="blocked", blocked_utc=timestamp(), blocked_reason=args.reason)


def read_decision(assessment, name):
    item = assessment[name]
    require(isinstance(item, dict) and item.get("decision") in ("applied", "no_change")
            and isinstance(item.get("reason"), str) and item["reason"].strip(),
            f"Record a decision and supported reason for {name}")
    decision = {"decision": item["decision"], "reason": item["reason"]}
    if item["decision"] == "applied":
        paths = item.get("files")
        require(isinstance(paths, list) and paths, f"Record the changed files for {name}")
        files = []
        for file in paths:
            path = Path(file)
            require(path.is_absolute() and path.is_file(), f"Expected an absolute path to a changed file: {file}")
            files.append({"path": path.resolve().as_posix(), "sha256": sha256(path)})
        decision["files"] = files
    return decision


def geometry_identity(root, reference):
    _, report = pinned_json(root, reference["path"], reference["sha256"])
    identity = report.get("geometry_identity")
    require(isinstance(identity, dict) and identity.get("schema_version") == 1,
            "Cross-part reuse requires an independently measured CAD geometry receipt")
    digest = identity.get("cad_sha256")
    require(isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest.lower()),
            "Invalid CAD digest in the geometry receipt")
    keys = ("solid_volume_mm3", "surface_area_mm2")
    numbers = tuple(identity.get(key) for key in keys)
    require(all(type(x) in (float, int) and math.isfinite(x) and x >= 0 for x in numbers) and numbers[1] > 0,
            "Geometry receipt needs measured solid volume and boundary area")
    moments = identity.get("surface_gyration_mm2")
    require(moments is None or isinstance(moments, list) and len(moments) == 3
            and all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in moments)
            and moments == sorted(moments), "Invalid geometry surface gyration measures")
    return digest.lower(), numbers, moments


def geometry_differs(first, second):
    _, a, a_gyration = first
    _, b, b_gyration = second
    if any(not math.isclose(x, y, rel_tol=1e-5, abs_tol=1e-6) for x, y in zip(a, b, strict=True)):
        return True
    return a_gyration is not None and b_gyration is not None and any(
        not math.isclose(x, y, rel_tol=1e-5, abs_tol=1e-6) for x, y in zip(a_gyration, b_gyration, strict=True))


def reuse_evidence(root, case, assessment, decisions):
    references = assessment.get("part_regressions", [])
    require(isinstance(references,list),"Part regressions must be an array of pinned reports")
    if not references:
        return {"status": "case_only" if any(d["decision"]=="applied" for d in decisions) else "not_applicable"}
    changed = {item["path"]:item["sha256"] for d in decisions for item in d.get("files",[])}
    require(changed,"A reuse claim needs a specific implementation revision")
    approved = check_inputs(root,case)
    suffixes = {".step",".stp",".sldprt",".sldasm"}
    original = {item["sha256"].lower() for item in approved if Path(item["path"]).suffix.lower() in suffixes}
    require(original,"The reviewed case must identify the approved geometry for a reuse comparison")
    receipts = []
    for ref in references:
        path, report = pinned_json(root,ref["path"],ref["sha256"])
        require(report["schema_version"]==1 and report["task_id"]!=case["task_id"] and
                report["inputs_verified"] is True and report["native_reopen_verified"] is True and
                report["numerical_status"]=="met","A second approved part must pass independent regression")
        model = check_reference(root,report["approved_model"])
        model_digest = report["approved_model"]["sha256"].lower()
        require(model.suffix.lower() in suffixes and model_digest not in original,
                "A reuse regression must use a different approved CAD input")
        evidence, verification = pinned_json(root,report["verification"]["path"],report["verification"]["sha256"])
        require(evidence!=path and verification["task_id"]==report["task_id"] and
                verification["approved_model_sha256"].lower()==model_digest and verification["inputs_verified"] is True and
                verification["native_reopen_verified"] is True and verification["physical_checks_passed"] is True,
                "The independent verification does not establish the passing part")
        score_case = dict(task_id=report["task_id"], verification_sha256=report["verification"]["sha256"])
        require(is_digest(report["comparison"]["sha256"]), "Missing regression comparison digest")
        _, comparison = pinned_json(root, report["comparison"]["path"], report["comparison"]["sha256"])
        score, _ = validate_score(root, score_case, evidence, verification, comparison)
        require(score == "met",
                "The regression verdict is not bound to its independent verification")
        geometry = report.get("geometry", {})
        first = [geometry_identity(root, ref) for ref in geometry.get("reviewed", ())]
        require(len(first) == len(original) and {row[0] for row in first} == original and "regression" in geometry,
                "Provide geometry receipts for each approved CAD and the passing regression model")
        second = geometry_identity(root, geometry["regression"])
        require(second[0] == model_digest, "Regression geometry receipt is not bound to its approved CAD")
        require(all(geometry_differs(row, second) for row in first),
                "Measured CAD geometry does not establish a different part")
        recorded = {Path(item["path"]).resolve().as_posix():item["sha256"].lower() for item in report["implementation"]}
        require(all(recorded.get(file)==digest for file,digest in changed.items()),
                "The passing part was not verified with these code and skill files")
        receipts.append({"path":path.as_posix(),"sha256":ref["sha256"].lower(),"task_id":report["task_id"],
                         "model_sha256":model_digest})
    return {"status":"cross_part_verified","reports":receipts}


def record_consolidation(args, ledger, case, root):
    require(case["stage"] in ("scored", "blocked"), "Consolidation follows a score or recorded blocker")
    assessment = read_json(args.assessment)
    require(assessment["task_id"] == case["task_id"], "Assessment belongs to a different case")
    if case.get("review"):
        require(assessment.get("review_key") == case["review"]["key"],
                "Assessment belongs to a different review")
    code = read_decision(assessment, "code")
    skill = read_decision(assessment, "skill")
    checks = assessment.get("checks", [])
    require(isinstance(checks, list) and all(
        isinstance(check, dict) and bool(check.get("command")) and
        type(check.get("exit_code")) is int and check["exit_code"] == 0 for check in checks
    ), "Record successful verification commands and their exit codes")
    require(checks or all(item["decision"] == "no_change" for item in (code, skill)),
            "Applied improvements require a successful verification command")
    review = {"schema_version": 1, "code": code, "skill": skill, "checks": checks,
              "reuse":reuse_evidence(root,case,assessment,(code,skill))}
    if case["stage"] == "scored":
        require(is_digest(case.get("comparison_sha256")), "Missing recorded comparison SHA-256")
        _, receipt_sha256, score = checked_score(root, case, case["comparison"], case["comparison_sha256"])
        require(score == case["score"], "Scoring status differs from the ledger")
        review["comparison_sha256"] = receipt_sha256
    else:
        review["blocked_reason"] = case["blocked_reason"]
    case.update(stage="consolidated", consolidation=review, consolidated_utc=timestamp())


def record_review_results(args, ledger, case, root):
    record_score(args, ledger, case, root)
    record_consolidation(args, ledger, case, root)


def update_experiment_tracker(batch, ledger):
    configured = ledger.get("experiment_tracker")
    if configured is None and not (batch.parent.parent / "experiment-tracker.json").is_file():
        return None
    from refresh_workbook import refresh

    try:
        config = batch.parent / configured if configured is not None else batch.parent.parent / "experiment-tracker.json"
        return refresh(config)
    except (KeyError, OSError, TypeError, ValueError, RuntimeError) as error:
        return {"status": "pending", "reason": str(error)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("next")
    operations = {
        "begin-dispatch": begin_dispatch,
        "record-thread": record_thread,
        "start-answer-clock": start_answer_clock,
        "retry-blind": retry_blind,
        "record-retry-result": record_retry_result,
        "record-verification": record_verification,
        "begin-review": begin_review,
        "record-review": record_review,
        "finish-review": finish_review,
        "retry-review": retry_review,
        "record-review-results": record_review_results,
        "record-score": record_score,
        "record-blocked": record_blocked,
        "record-consolidation": record_consolidation,
    }
    parsers = {}
    readonly_ledger_actions = ("check-inputs", "check-handoff", "seal-handoff")
    for action in (*operations, *readonly_ledger_actions):
        parsers[action] = commands.add_parser(action)
        parsers[action].add_argument("task_id")
    thread = parsers["record-thread"]
    identity = thread.add_mutually_exclusive_group(required=True)
    identity.add_argument("--thread-id")
    identity.add_argument("--client-thread-id")
    thread.add_argument("--host-id")
    blind_retry = parsers["retry-blind"]
    blind_retry.add_argument("--thread-id", required=True)
    blind_retry.add_argument("--turn-id", required=True)
    blind_retry.add_argument("--reason", required=True)
    blind_retry.add_argument("--adapter", type=Path)
    retry = parsers["record-retry-result"]
    retry.add_argument("result", type=Path)
    retry.add_argument("sha256")
    retry.add_argument("--thread-id", required=True)
    retry.add_argument("--reason", required=True)
    for action in ("begin-review", "record-review", "finish-review", "retry-review"):
        parsers[action].add_argument("--thread-id", required=True)
    parsers["begin-review"].add_argument("--blind-turn-id", required=True)
    parsers["record-review"].add_argument("--turn-id", required=True)
    parsers["finish-review"].add_argument("--turn-id", required=True)
    parsers["retry-review"].add_argument("--turn-id")
    parsers["retry-review"].add_argument("--reason", required=True)
    parsers["check-handoff"].add_argument("result", type=Path)
    parsers["check-handoff"].add_argument("sha256")
    parsers["seal-handoff"].add_argument("draft", type=Path)
    parsers["seal-handoff"].add_argument("--retry-directory", type=Path,
                                         help="Seal in this subdirectory of the current attempt; resolve draft and artifacts there")
    parsers["seal-handoff"].add_argument("--terminal-receipt", help="Coordinator's terminal receipt relative to the timed attempt")
    parsers["record-verification"].add_argument("receipt", type=Path)
    parsers["record-score"].add_argument("comparison", type=Path)
    parsers["record-review-results"].add_argument("comparison", type=Path)
    parsers["record-review-results"].add_argument("assessment", type=Path)
    parsers["record-blocked"].add_argument("reason")
    parsers["record-consolidation"].add_argument("assessment", type=Path)
    args = parser.parse_args()
    path = args.batch.resolve(strict=True)
    if args.command == "next":
        ledger = read_json(path)
        output = next_action(ledger)
    elif args.command in readonly_ledger_actions:
        ledger = read_json(path)
        case = find_case(ledger, args.task_id)
        if args.command == "check-inputs":
            files = check_inputs(path.parent, case)
            output = {"task_id": case["task_id"], "inputs_verified": True, "file_count": len(files),
                      "input_manifest_sha256": case["input_manifest_sha256"],
                      "exact_allowlist": "allowed_input_paths" in case}
        elif args.command == "check-handoff":
            output = check_handoff(path.parent, ledger, case, args.result, args.sha256)
        else:
            output = seal_handoff(path.parent, ledger, case, args.draft, retry_directory=args.retry_directory,
                                  terminal_receipt=args.terminal_receipt)
    else:
        with edit_ledger(path) as ledger:
            require(next_action(ledger).get("task_id") == args.task_id,
                    "Finish the previous case before advancing this case")
            case = find_case(ledger, args.task_id)
            operations[args.command](args, ledger, case, path.parent)
            output = next_action(ledger)
            ledger["status"] = "completed" if output["action"] == "complete" else "running"
            if output["action"] == "complete":
                ledger["workflow_completed_utc"] = timestamp()
    if args.command not in readonly_ledger_actions:
        tracker = update_experiment_tracker(path, ledger)
        if tracker:
            output["excel_refresh"] = tracker
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, TypeError, ValueError, OverflowError) as exc:
        print(f"Batch state error: {exc}", file=sys.stderr)
        sys.exit(2)
