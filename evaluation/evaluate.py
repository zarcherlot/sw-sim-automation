"""Evaluate a frozen design across cases from sealed runs and independent receipts."""
import argparse
from pathlib import Path
import re
import sys
from types import SimpleNamespace

if __package__:
    from . import decision, grade
else:
    import decision
    import grade


require = grade.require
TOKEN = re.compile(r"^G[0-3]\.[a-z][a-z0-9_]*$")
SHA256 = re.compile(r"[a-fA-F0-9]{64}")


class MissingInputBinding(ValueError):
    pass


def approved_ref(ref):
    path = Path(ref["path"])
    require(path.is_absolute() and SHA256.fullmatch(ref["sha256"]),
            "Use an absolute path and SHA-256 for each run artifact")
    return path.resolve(), ref["sha256"]


def replay_run(entry, case_id, revision, run_id, approved_inputs):
    expected = dict(case_id=case_id, design_revision=revision, run_id=run_id)
    if "verification" in entry:
        approved_manifest = approved_inputs.get("input_manifest_sha256")
        if approved_manifest is None:
            raise MissingInputBinding(f"No approved input manifest for run {run_id}")
        receipt, receipt_hash = approved_ref(entry["verification"])
        proof, _, seal = grade.read_verification(receipt, receipt_hash)
        for record in (proof, seal):
            require(record["task_id"] == case_id and record["design_revision"] == revision and record["run_id"] == run_id,
                    "Run belongs to another case, design or run ID")
        require(proof["input_manifest_sha256"].lower() == approved_manifest.lower(),
                f"Run {run_id} uses an input manifest different from the approved physical case")
        require(type(proof["physical_checks_passed"]) is bool, "Invalid physical check status")
        return proof["observations"], proof["physical_checks_passed"], receipt
    approved_case = approved_inputs.get("replay_case_sha256", {}).get(run_id)
    if approved_case is None:
        raise MissingInputBinding(f"No approved physical case file for replay of run {run_id}")
    case_file, case_hash = approved_ref(entry["case"])
    require(case_hash.lower() == approved_case.lower(),
            f"Run {run_id} uses a case file different from the approved physical case")
    seal_file, seal_hash = approved_ref(entry["seal"])
    root = Path(entry["run_directory"])
    require(root.is_absolute(), "Use an absolute sealed run directory")
    args = SimpleNamespace(case=case_file, case_sha256=case_hash, seal=seal_file, seal_sha256=seal_hash, run_dir=root)
    case, seal = grade.read_json(case_file, case_hash), grade.read_json(seal_file, seal_hash)
    require(case["evaluation_identity"] == expected, "The frozen physical case names another case, design or run")
    _, observation, checks = grade.recheck_static(args, seal, case)
    if "region_ref" in case["expected"]:
        observation["metric"]["region_ref"] = case["expected"]["region_ref"]
    observation["checks"] = dict.fromkeys(checks, "pass")
    return {case["observation_id"]: observation}, observation["numerically_valid"] is True, seal_file


def observation_from(run, model_hash, metric_id, expected_metric):
    observations, _, _ = run
    if metric_id not in observations:
        return None
    row = observations[metric_id]
    require(row["model"]["sha256"].lower() == model_hash, "Result belongs to another approved model")
    require(decision.matches_metric(expected_metric, row["metric"]), "Criterion metric scope mismatch")
    return row


def item_decision(criterion, model_hash, approved_inputs, selected, available, revision, cache):
    case_id, criterion_id = criterion["case_id"], criterion["id"]
    metric_id = criterion.get("observation_id", criterion_id)
    report = dict(case_id=case_id, criterion_id=criterion_id, verdict_ref=None)
    if not selected or selected["primary_run_id"] not in available:
        return dict(report, **decision.decide(criterion["limit"], None, criterion["decision_basis"],
                                             validity="insufficient", reason="PRIMARY_RUN_MISSING"))

    def load_run(run_id):
        key = case_id, run_id
        if key not in cache:
            cache[key] = replay_run(available[run_id], case_id, revision, run_id, approved_inputs)
        return cache[key]

    try:
        run_id = selected["primary_run_id"]
        primary = load_run(run_id)
        expected_metric = criterion["metric"]
        row = observation_from(primary, model_hash, metric_id, expected_metric)
        if row is None:
            return dict(report, **decision.decide(criterion["limit"], None, criterion["decision_basis"],
                                                 validity="insufficient", reason="METRIC_EVIDENCE_MISSING"))
        results = [(run_id, row, primary[1])]
        for support_id in selected["supporting_run_ids"]:
            if support_id not in available:
                continue
            support_run = load_run(support_id)
            supporting = observation_from(support_run, model_hash, metric_id, expected_metric)
            if supporting is not None:
                require(all(supporting[key] == row[key] for key in ("model", "load_case", "metric")),
                        "Supporting observation describes a different physical binding")
                results.append((support_id, supporting, support_run[1]))
        check_ids = criterion["required_checks"]
        if any(record.get("checks", {}).get(check) == "fail"
               for _, record, _ in results for check in check_ids):
            return dict(report, **decision.decide(criterion["limit"], None, criterion["decision_basis"],
                                                 validity="invalid", reason="REQUIRED_CHECK_FAILED"))
        usable = {key: record for key, record, physical in results
                  if physical and record.get("numerically_valid") is True}
        if run_id not in usable:
            return dict(report, **decision.decide(criterion["limit"], None, criterion["decision_basis"],
                                                 validity="insufficient", reason="METRIC_EVIDENCE_MISSING"))
        if any(all(record.get("checks", {}).get(check) != "pass" for record in usable.values())
               for check in check_ids):
            return dict(report, **decision.decide(criterion["limit"], None, criterion["decision_basis"],
                                                 validity="insufficient", reason="REQUIRED_CHECK_MISSING"))
        band = None
        if criterion["decision_basis"] == "band" and criterion["limit"] is not None and row.get("band") is not None:
            evidence = row["band"]
            related = evidence["evidence_run_ids"]
            require(isinstance(evidence["method"], str) and evidence["method"].strip() and
                    isinstance(related, list) and run_id in related and len(set(related)) == len(related),
                    "Band needs a method and unique evidence run IDs including its nominal run")
            if set(related) <= usable.keys():
                band = [evidence["lower"], evidence["upper"]]
        result = decision.decide(criterion["limit"], row["value"], criterion["decision_basis"], band)
        report["verdict_ref"] = str(primary[2])
        return dict(report, **result)
    except MissingInputBinding as exc:
        missing = decision.decide(criterion["limit"], None, criterion["decision_basis"],
                                  validity="insufficient", reason="APPROVED_INPUT_BINDING_MISSING")
        return dict(report, **missing, detail=str(exc))
    except (ValueError, KeyError, TypeError, OSError, IndexError, AttributeError, OverflowError) as exc:
        error = decision.decide(criterion["limit"], None, criterion["decision_basis"],
                                validity="invalid", reason="RUN_EVIDENCE_INVALID")
        return dict(report, **error, detail=str(exc))


def evaluate(args):
    selection = grade.read_json(args.evaluation_set, args.evaluation_set_sha256)
    contract = grade.read_json(args.contract, args.contract_sha256)
    registry = grade.read_json(args.runs, args.runs_sha256)
    require(all(type(doc["schema_version"]) is int and doc["schema_version"] == 1
                for doc in (selection, contract, registry)) and selection["kind"] == "evaluation_set",
            "Unsupported evaluation set, contract or run registry")
    contract_id, revision = contract["contract_id"], contract["design_revision"]
    require(isinstance(contract_id, str) and contract_id and isinstance(revision, str) and revision and
            (selection["contract_id"], selection["design_revision"]) == (contract_id, revision),
            "The evaluation set names a different contract or design")
    criteria = contract["criteria"]
    model_hashes = contract["case_models"]
    identifiers = set()
    for criterion in criteria:
        case_id, criterion_id = criterion["case_id"], criterion["id"]
        require(criterion["kind"] == "criterion" and type(criterion["schema_version"]) is int and
                criterion["schema_version"] == 1 and isinstance(criterion_id, str) and criterion_id and
                (case_id, criterion_id) not in identifiers and
                re.fullmatch(r"[a-fA-F0-9]{64}", model_hashes[case_id]), "Invalid or repeated criterion")
        checks = criterion["required_checks"]
        require(isinstance(checks, list) and checks and all(TOKEN.fullmatch(check) for check in checks) and
                len(set(checks)) == len(checks), "A criterion needs unique required check IDs")
        require(criterion["decision_basis"] in {"point", "band"}, "Invalid decision basis")
        if criterion["limit"] is not None:
            require(isinstance(criterion["limit_source"], str) and criterion["limit_source"].strip(),
                    "A numerical limit needs a declared source")
        decision.bounds(criterion["limit"])
        identifiers.add((case_id, criterion_id))
    cases = {case_id for case_id, _ in identifiers}
    require(cases and set(model_hashes) == cases, "List the approved model digest for each evaluated case")
    case_inputs = contract.get("case_inputs", {})
    require(isinstance(case_inputs, dict) and case_inputs.keys() <= cases, "Invalid approved case inputs")
    for case_id, binding in case_inputs.items():
        require(isinstance(binding, dict) and binding.keys() <= {"input_manifest_sha256", "replay_case_sha256"},
                f"Invalid approved input binding for {case_id}")
        if "input_manifest_sha256" in binding:
            require(isinstance(binding["input_manifest_sha256"], str) and SHA256.fullmatch(binding["input_manifest_sha256"]),
                    f"Invalid approved input manifest digest for {case_id}")
        replays = binding.get("replay_case_sha256", {})
        require(isinstance(replays, dict) and all(run_id and isinstance(digest, str) and SHA256.fullmatch(digest)
                                                 for run_id, digest in replays.items()),
                f"Invalid approved replay case digests for {case_id}")
    by_case, used = {}, set()
    for row in selection["case_runs"]:
        case_id, primary, supporting = (row[key] for key in ("case_id", "primary_run_id", "supporting_run_ids"))
        require(case_id in cases and case_id not in by_case and isinstance(supporting, list), "Invalid case/run mapping")
        run_ids = [primary, *supporting]
        require(all(isinstance(key, str) and key for key in run_ids) and
                len(set(run_ids)) == len(run_ids) and not used.intersection(run_ids), "Run IDs must be unique within the set")
        by_case[case_id] = row
        used.update(run_ids)
    available = registry["runs"]
    require(isinstance(available, dict), "Expected run records keyed by ID")
    policy = contract.get("planning", {})
    remaining, minimum = (policy.get(key) for key in ("remaining_solves", "minimum_additional_solves"))
    require(all(value is None or (type(value) is int and value >= 0) for value in (remaining, minimum)),
            "Budgets must be nonnegative counts or null")
    require(policy.get("intent", "assess") in {"assess", "benchmark", "characterize", "improve"},
            "Invalid evaluation intent")

    cache = {}
    items = [item_decision(row, model_hashes[row["case_id"]].lower(), case_inputs.get(row["case_id"], {}),
                           by_case.get(row["case_id"]),
                           available, revision, cache) for row in criteria]
    statuses = {item["compliance"] for item in items}
    pending = sum(item["compliance"] in {"indeterminate", "not_evaluated"} for item in items)
    if "unmet" in statuses:
        overall = "some_unmet"
    elif pending:
        overall = "undetermined"
    else:
        overall = "all_met" if "met" in statuses else "not_requested"
    next_actions = {decision.action(item, policy) for item in items}
    # Resolve blockers for pending cases before using a budgeted action on a known result.
    priorities = ("repair_model", "recover_run", "request_input", "collect_evidence", "audit_reference",
                  "stop_budget", "stop_stalled", "refine_mesh", "revise_design", "deliver")
    action = next(action for action in priorities if action in next_actions)
    state = {"deliver": "complete", "request_input": "needs_input", "collect_evidence": "needs_input",
             "stop_budget": "stopped_budget", "stop_stalled": "stopped_no_progress"}.get(action, "continue")
    return dict(kind="task_verdict", schema_version=1, contract_id=contract_id, design_revision=revision,
                overall=overall, task_state=state, coverage=dict(required=len(items), decided=len(items)-pending,
                                                               pending=pending), items=items,
                reason_code=action.upper(), next_action=action, remaining_solves=remaining,
                minimum_additional_solves=minimum)


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("evaluation-set", "contract", "runs", "output"):
        parser.add_argument("--"+name, type=Path, required=True)
    for name in ("evaluation-set", "contract", "runs"):
        parser.add_argument("--"+name+"-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        out = evaluate(args)
        grade.write_report(args.output, out)
        return {"some_unmet": 3, "undetermined": 4}.get(out["overall"], 0)
    except (ValueError, KeyError, TypeError, OSError, IndexError, AttributeError, OverflowError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
