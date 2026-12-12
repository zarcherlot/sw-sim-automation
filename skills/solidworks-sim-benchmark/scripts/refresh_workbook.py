"""Refresh the experiment workbook from the candidate catalog and benchmark ledgers."""

import argparse
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from xml.sax.saxutils import quoteattr
from zipfile import ZIP_DEFLATED, ZipFile

from batch_state import file_lock, pinned_json, require, validate_score
from comparison_evidence import comparison_metrics, first_number as number, is_digest, validate_comparison


BEIJING = timezone(timedelta(hours=8))
EXCEL_EPOCH = datetime(1899, 12, 30)
VERDICTS = {"met": "达标", "unmet": "超差", "indeterminate": "不可判定"}
DECISIONS = {"applied": "已更新", "no_change": "无需改动"}
STAGES = {
    "prepared": ("待完成", "已排队"),
    "dispatching": ("进行中", "派发中"),
    "running": ("进行中", "实机盲算"),
    "verified": ("进行中", "已验封"),
    "review_dispatching": ("进行中", "派发评测"),
    "reviewing": ("进行中", "参考比对与沉淀"),
    "review_complete": ("进行中", "评测待落账"),
    "scored": ("进行中", "已评分待沉淀"),
    "blocked": ("受阻", "等待处理"),
    "consolidated": ("已完成", "已评测与沉淀"),
}
TIME_KEYS = ("consolidated_utc", "scored_utc", "blocked_utc", "verified_utc", "launched_utc", "dispatch_recorded_utc")
STUDIES = {"static": "静力", "compression": "压缩", "lateral": "横向"}
METRICS = {
    "max_displacement_mm": "最大合位移",
    "max_displacement_compression_mm": "最大合位移",
    "max_displacement_lateral_mm": "最大合位移",
    "max_von_mises_MPa": "最大 von Mises 应力",
    "max_shear_stress_MPa": "最大 Tresca 应力",
    "max_principal_MPa": "最大主应力",
    "buckling_load_factor": "一阶屈曲因子",
}
OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def excel_time(instant):
    local = instant.astimezone(BEIJING).replace(tzinfo=None)
    return (local - EXCEL_EPOCH).total_seconds() / 86400


def record_time(*stamps):
    values = [excel_time(datetime.fromisoformat(value)) for value in stamps if value]
    return max(values, default=None)


def mapping(value):
    return value if isinstance(value, dict) else {}


def decision_label(value):
    if isinstance(value, str):
        return DECISIONS.get(value, value)
    return DECISIONS.get(mapping(value).get("decision"), "")


def insufficient_metrics(report):
    return [(key, dict(row, numerical_status="indeterminate", compliance="indeterminate"))
            for key, row in comparison_metrics(report, allow_incomplete=True)]


def metric_result(key, metric, proof, study_id, overall):
    if "compliance" in metric and isinstance(metric.get("observation"), dict):
        paired = mapping(metric.get("comparison"))
        issues = metric.get("issues")
        issues = [item for item in issues if isinstance(item, dict)] if isinstance(issues, list) else []
        observation = metric["observation"]
        reference = mapping(metric.get("reference"))
        metric = metric | {"numerical_status":metric["compliance"], "pairable":bool(paired),
                           "pairing_issues":[f"{item.get('field', '')} ({item.get('reason', '')})" for item in issues]}
        if paired:
            tolerance = mapping(reference.get("tolerance"))
            metric.update(value=paired.get("value"),reference_value=paired.get("target"),unit=paired.get("unit"),
                          relative_tolerance=number(tolerance.get("relative"), metric.get("relative_tolerance")),
                          absolute_tolerance=number(tolerance.get("absolute"), metric.get("absolute_tolerance")),
                          denominator_in_metric_units=paired.get("relative_scale_in_reported_units"))
            metric.pop("reference",None)
        else:
            measured_unit = mapping(observation.get("metric")).get("unit")
            metric.update(value=observation.get("value"),unit=measured_unit)
            if mapping(reference.get("metric")).get("unit")!=measured_unit:
                metric.pop("reference",None)
    levels = proof.get("levels", [])
    finest = levels[-1] if levels else {}
    reference = metric.get("reference")
    tol = metric.get("tol") or metric.get("published_tolerance")
    if isinstance(reference, dict):
        tol = reference.get("tol", tol)
        reference = reference.get("value")
    tol = mapping(tol)
    unit = metric.get("unit") or proof.get("metric", {}).get("unit")
    if not unit and key.startswith("max_displacement_") and key.endswith("_mm"):
        unit = "mm"
    native_ures = finest.get("max_displacement_mm") if key.startswith("max_displacement_") else None
    verdict = VERDICTS.get(metric.get("numerical_status") or metric.get("status"))
    if verdict is None and overall in (VERDICTS["met"], VERDICTS["unmet"]):
        within = metric.get("within_tolerance")
        if not isinstance(within, bool):
            within = metric.get("within_published_relative_tolerance")
        if isinstance(within, bool):
            verdict = VERDICTS["met" if within else "unmet"]
    if verdict is None:
        verdict = overall
    issues = metric.get("pairing_issues") or []
    note = ""
    if isinstance(issues, (list, str)) and issues:
        note = str(issues[0])
    elif metric.get("difference_kind") == "descriptive":
        note = "描述性差值。"
    pairing_scope = metric.get("pairing_scope") or {}
    compare_magnitudes = (
        metric.get("comparison_basis") in ("magnitude", "value = abs(native_signed_value)")
        or metric.get("comparison_mode") == "magnitude"
        or bool(metric.get("magnitude_basis"))
        or (isinstance(pairing_scope, dict) and pairing_scope.get("value_mode") == "abs(global_component)")
    )
    if compare_magnitudes:
        note = "按幅值比较。" + note
    context = []
    time = number(metric.get("actual_time_s"), metric.get("evaluated_time_s"))
    unspecified_time = time is not None and "published_time_s" in metric and metric["published_time_s"] is None
    column = metric.get("published_column") or (metric.get("reference_column") if unspecified_time else None)
    for text, label in ((column, "发布列"), (metric.get("actual_model"), "复算来源")):
        if isinstance(text, str) and text.strip():
            context.append(f"{label} {text.rstrip('。．. ')}。")
    if time is not None:
        context.append(f"复算时刻 {time:g} s。")
    unpaired = metric.get("pairable") is False or unspecified_time
    denominator = number(metric.get("denominator_in_metric_units"))
    denominator_contains_zero = False
    reading_interval = metric.get("reference_reading_interval")
    if isinstance(reading_interval, (list, tuple)) and len(reading_interval) == 2:
        lower, upper = map(number, reading_interval)
        if lower is not None and upper is not None and lower <= upper:
            context.append(f"发布读值范围 [{lower:.6g}, {upper:.6g}] {unit or ''}。")
            denominator_contains_zero = denominator is None and lower <= 0 <= upper
            if denominator_contains_zero:
                context.append("发布读值范围含 0，相对偏差分母无法确定。")
                difference = number(metric.get("difference_value_minus_reference"))
                if difference is not None:
                    context.append(f"复算值减发布估读值为 {difference:.6g} {unit or ''}。")
    if unpaired:
        for field in ("pairing", "condition", "time_basis"):
            text = metric.get(field)
            if isinstance(text, str) and text.strip():
                context.append(text)
        difference = number(metric.get("conditional_difference_actual_minus_published_C"),
                            metric.get("signed_difference") if unspecified_time else None)
        if difference is not None:
            context.append(f"条件差（复算值减发布值） {difference:.6g} {unit or ''}。")
    return {
        "study": STUDIES.get(study_id, study_id or ""), "metric": METRICS.get(key, key), "unit": unit,
        "actual": number(metric.get("value"), metric.get("solidworks_value"), metric.get("solidworks_mm"),
                         metric.get("native_max_displacement_mm"), metric.get("actual_value"), native_ures),
        "reference": number(reference, metric.get("reference_value"), metric.get("reference_mm"),
                            metric.get("published_value")),
        "compareMagnitudes": compare_magnitudes,
        "skipRelativeComparison": unpaired or denominator_contains_zero,
        "errorDenominator": denominator,
        "relativeTolerance": number(metric.get("relative_tolerance"), tol.get("value") if tol.get("kind") == "rel" else None),
        "absoluteTolerance": number(metric.get("absolute_tolerance"), tol.get("value") if tol.get("kind") == "abs" else None),
        "verdict": verdict, "mesh": number(finest.get("size_mm"), metric.get("solidworks_mesh_mm")),
        "meshChange": number(proof.get("fine_mesh_relative_change")),
        "reactionResidual": number(finest.get("force_balance_residual_N")),
        "note": " ".join(filter(None, [note, *context])),
    }


def ledger_experiment(batch, ledger_path, case):
    status, stage = STAGES[case["stage"]]
    blocked = case.get("blocked_reason") or ""
    if blocked:
        status, stage = "受阻", "等待处理"
    review = case.get("review", {})
    when = record_time(*(case.get(key) for key in TIME_KEYS), review.get("completed_utc"),
                       review.get("started_utc"), review.get("dispatch_recorded_utc"), batch.get("created_local"))
    has_score = "score" in case or bool(case.get("comparison"))
    verdict = VERDICTS["indeterminate"] if has_score else ""
    consolidation = mapping(case.get("consolidation"))
    event = {
        "id": case["task_id"], "status": status, "stage": stage, "verdict": verdict,
        "time": when, "attempt": case.get("attempt"), "batch": batch["batch_id"],
        "source": ledger_path.as_uri(), "code": decision_label(consolidation.get("code")),
        "skill": decision_label(consolidation.get("skill")),
    }
    root = ledger_path.parent
    proof, score, annotations, notes = {}, {}, {}, [blocked]
    verification = None
    metrics = []
    try:
        if case.get("verification"):
            verification, proof = pinned_json(root, case["verification"], case["verification_sha256"])
            event["source"] = verification.as_uri()
        if case.get("comparison_annotations"):
            added = case["comparison_annotations"]
            _, annotation = pinned_json(ledger_path.parent, added["path"], added["sha256"])
            require(annotation["task_id"] == case["task_id"] and
                    annotation["case_result_sha256"] == case["case_result_sha256"],
                    "Comparison annotations belong to a different seal")
            annotations = annotation["studies"]
    except (KeyError, OSError, TypeError, ValueError):
        notes.append("台账所列验封或评测注记凭证缺失或摘要不符。")
    if has_score:
        try:
            require(is_digest(case.get("comparison_sha256")), "Missing recorded comparison SHA-256")
            path, score = pinned_json(root, case["comparison"], case["comparison_sha256"])
            event["source"] = path.as_uri()
            archived = "reference_package" not in case and "observations" not in proof
            if archived:
                notes.append("历史登记值，仅复核表内算术，未通过独立原值及参考包重算。")
            checked, verified_metrics = validate_score(root, case, verification, proof, score, archive=archived)
            require(case.get("score", checked) == checked, "Comparison conclusion differs from the ledger")
            metrics = verified_metrics
            verdict = event["verdict"] = VERDICTS[checked]
        except (KeyError, OSError, TypeError, ValueError):
            notes.append("评分证据不足或与台账记录不符。")
            metrics = insufficient_metrics(score)

    studies = proof.get("studies") or ([proof] if proof else [])
    by_id = {study.get("id", "static"): study for study in studies}
    by_key = {study.get("metric", {}).get("key"): study for study in studies}
    measurements = {(row.get("study_id"), row.get("key")): row for row in (proof.get("metrics") or [])
                    if isinstance(row, dict) and row.get("levels")}
    study_ids = {row["study_id"] for row in (proof.get("metrics") or [])
                 if isinstance(row, dict) and row.get("study_id")}
    verified_study = next(iter(study_ids)) if len(study_ids) == 1 else None
    provenance = ""
    conditions = case.get("frozen_conditions", {})
    native_scope = proof.get("native_result_scope", conditions.get("native_result_scope"))
    if native_scope in ("mesh only", "native mesh only"):
        method = str(proof.get("method") or conditions.get("solver_method") or "").rstrip("。．. ")
        if proof.get("native_reopen_verified") is True:
            provenance = "原生 CWR 网格已重开核对。"
            if method:
                provenance += f"{method}。"
        elif native_scope == "mesh only":
            provenance = (f"计划重开原生 CWR 网格，并用 {method} 独立复算。"
                          if method else "计划重开原生 CWR 网格并独立复算。")
    if not metrics:
        if measurements:
            metrics = [(key, row) for (_, key), row in measurements.items()]
        else:
            for study in studies:
                key = study.get("metric", {}).get("key")
                if not key and study.get("levels") and "max_displacement_mm" in study["levels"][-1]:
                    key = "max_displacement_mm"
                if key:
                    metrics.append((key, {"study_id": study.get("id", "static")}))
    output = []
    for key, metric in metrics:
        if not key:
            continue
        study_id = metric.get("study_id")
        evidence = (measurements.get((study_id, key)) or by_id.get(study_id) or by_key.get(key)
                    or (studies[0] if len(studies) == 1 else {}))
        row = metric_result(key, metric, evidence, study_id or evidence.get("id") or verified_study or "static", verdict)
        pairing = annotations.get(study_id, {})
        pairing_note = pairing.get("note", "")
        if pairing.get("mode_pairing_confirmed") is False:
            row.update(skipRelativeComparison=True, meshChange=None)
        mesh_note = "该指标未通过网格门槛。" if provenance and evidence.get("mesh_gate") is False else ""
        restraint_note = "该指标未通过平移约束门槛。" if provenance and evidence.get("translation_constraint_gate") is False else ""
        metric_notes = [*notes, pairing_note, provenance, mesh_note, restraint_note, row["note"]]
        output.append(event | row | {"note": " ".join(filter(None, metric_notes))})
    if not output:
        output.append(event | {"note": " ".join(filter(None, [*notes, provenance]))})
    supplemental = case.get("supplemental_review")
    if status == "受阻" and supplemental:
        try:
            require(is_digest(supplemental.get("comparison_sha256")), "Missing supplemental comparison SHA-256")
            path, independent = pinned_json(ledger_path.parent, supplemental["comparison"],
                                            supplemental["comparison_sha256"])
            require(independent["task_id"] == case["task_id"], "Independent comparison belongs to another case")
            descriptors = case["frozen_checks"]["outputs"]
            if not comparison_metrics(independent) and len(descriptors) == 1 and "open_source_value" in independent:
                independent = independent | {"metric": descriptors[0]["key"], "value": independent["open_source_value"]}
            checked, independent_metrics = validate_comparison(independent, status_key="open_source_numerical_status", archive=True)
            for key, metric in independent_metrics:
                row = metric_result(key, metric, {}, "开源复算", VERDICTS[checked])
                output.append(event | row | {"source": path.as_uri(), "note": blocked or row["note"]})
        except (KeyError, OSError, TypeError, ValueError):
            output.append(event | {"study": "开源复算", "verdict": "不可判定",
                                  "note": "独立复算的评分证据不足或与台账记录不符。"})
    release = case.get("supplemental_release")
    if release:
        try:
            path, receipt = pinned_json(ledger_path.parent, release["path"], release["sha256"])
            require(receipt["task_id"] == case["task_id"] and receipt["case_result_sha256"] == case["case_result_sha256"]
                    and receipt["passed"] is True, "Supplemental release evidence does not match the sealed case")
            output.append(event | {"study": "发布复验", "metric": "独立输出目录", "verdict": "达标",
                                  "time": record_time(release["verified_utc"]), "source": path.as_uri(),
                                  "note": "同目录和分目录调用均通过，重放结果与封存数值一致。"})
        except (KeyError, OSError, ValueError):
            output.append(event | {"study": "发布复验", "metric": "独立输出目录", "verdict": "不可判定",
                                  "note": "补充复验凭证缺失、摘要不符或未通过。"})
    return event | {"results": output}


def historical_experiment(source, data, path, *, root=None):
    kind = source["kind"]
    expected = source.get("sha256")
    if kind == "comparison" or expected is not None:
        require(isinstance(expected, str) and sha256(data).hexdigest() == expected.lower(),
                f"Historical record fingerprint differs: {path}")
    record = json.loads(data)
    require(record["task_id"] == source["task_id"], f"Historical task differs: {path}")
    event = {"id": record["task_id"], "status": "待完成", "stage": "历史结果待归档",
             "time": excel_time(datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)),
             "batch": "本地历史", "source": path.as_uri()}
    output = []
    if kind == "comparison":
        note = ""
        try:
            if "independent_verification" in record or "independent_verification_sha256" in record:
                base = root or path.parent
                digest = record["independent_verification_sha256"]
                require(is_digest(digest), "Missing archived verification SHA-256")
                verification, proof = pinned_json(base, path.parent / record["independent_verification"], digest)
                case = dict(task_id=source["task_id"], verification_sha256=digest)
                checked, metrics = validate_score(base, case, verification, proof,
                                                  record | {"independent_verification": verification}, archive=True)
            else:
                checked, metrics = validate_comparison(record, archive=True)
        except (KeyError, OSError, TypeError, ValueError):
            checked, note = "indeterminate", "历史评分证据不足。"
            metrics = insufficient_metrics(record)
        event["verdict"] = VERDICTS[checked]
        for key, metric in metrics:
            observation = mapping(metric.get("observation"))
            study_id = metric.get("study_id") or observation.get("study_id") or record.get("study_id")
            row = metric_result(key, metric, {}, study_id, event["verdict"])
            output.append(event | row | {"note": " ".join(filter(None, [note, row["note"]]))})
        if not output:
            output.append(event | {"note": note})
    elif kind == "cadworld":
        event["verdict"] = "不可判定"
        for label, variant in (("原盲算", "baseline"), ("二次单元对照", "quadratic_same_nominal_limits")):
            for key, metric in record["metrics"].items():
                ref = metric["reference"]
                output.append(event | {
                    "study": label, "metric": METRICS.get(key, key), "unit": key.rsplit("_", 1)[1],
                    "actual": metric["native_results"][variant]["value"], "reference": ref["value"],
                    "relativeTolerance": ref["tol"]["value"], "mesh": record["baseline"]["nominal_mesh_limits_mm"][0],
                    "note": "题面指定一阶四面体，发布参考采用二阶。保留描述性数差。",
                })
    elif kind == "fcvm_buckling":
        checks = record["eigenvalue_checks"]
        event["verdict"] = "参考带内" if checks["published_numeric_band_pass"] else "超出参考带"
        output.append(event | {
            "study": "网格独立复算", "metric": METRICS["buckling_load_factor"], "unit": "无量纲",
            "actual": checks["result"], "reference": checks["published_lambda1"],
            "relativeTolerance": checks["published_tolerance"],
            "mesh": next(level["global_mesh_mm"] for level in checks["mesh_levels"] if level["lambda1"] == checks["result"]),
            "meshChange": checks["last_uniform_relative_change"],
            "note": "用 SOLIDWORKS 四面体网格独立求解。原生屈曲研究授权失败。",
        })
    else:
        raise ValueError(f"Unrecognized historical record: {source['kind']}")
    return event | {"results": output}


def collect(config, catalog, sources, history, ledgers, *, history_root=None):
    tasks = {}
    for line in sources[catalog].decode("utf-8-sig").splitlines():
        if line.strip():
            task = json.loads(line)
            identifier = task["task_id"]
            require(identifier not in tasks, f"Candidate catalog repeats {identifier}")
            tasks[identifier] = task
    require(tasks, "Candidate catalog is empty")
    experiments = defaultdict(list)
    release = Path(config.get("source_root") or catalog.parent.parent).resolve()
    catalog_digest = sha256(sources[catalog]).hexdigest()
    legacy_bindings = config.get("legacy_release_bindings", {})
    unbound_ledgers = []
    for path in ledgers:
        batch = json.loads(sources[path])
        declared_digest = batch.get("source_catalog_sha256")
        declared_root = batch.get("source_root")
        digest_matches = declared_digest is None or (
            isinstance(declared_digest, str) and declared_digest.lower() == catalog_digest)
        if not isinstance(declared_root, str) or not declared_root.strip():
            if not digest_matches:
                continue
            binding = legacy_bindings.get(path)
            if binding is None:
                unbound_ledgers.append({"path": path.as_posix(), "reason": "missing_release_root"})
                continue
            if (Path(binding["source_root"]) != release or binding["catalog_sha256"].lower() != catalog_digest or
                    binding["ledger_sha256"].lower() != sha256(sources[path]).hexdigest()):
                unbound_ledgers.append({"path": path.as_posix(), "reason": "legacy_release_binding_mismatch"})
                continue
        else:
            if (path.parent / declared_root).resolve() != release:
                continue
            if not digest_matches:
                unbound_ledgers.append({"path": path.as_posix(), "reason": "catalog_digest_mismatch"})
                continue
        for case in batch["cases"]:
            require(case["task_id"] in tasks, f"Case absent from the release catalog: {case['task_id']}")
            experiments[case["task_id"]].append(ledger_experiment(batch, path, case))
    for source, path in history:
        require(source["task_id"] in tasks, f"Historical task absent from the release catalog: {source['task_id']}")
        experiments[source["task_id"]].append(historical_experiment(source, sources[path], path, root=history_root))

    overview, results = [], []
    for identifier, task in tasks.items():
        runs = experiments[identifier]
        results.extend(row for run in runs for row in run["results"])
        fallback = {"status": "待完成", "stage": "未排期", "source": catalog.as_uri()}
        if task.get("status") != "active":
            fallback |= {"stage": "发布状态待核对"}
        current = max(runs, key=lambda row: (row["batch"] != "本地历史", row["time"] or 0), default=fallback)
        overview.append({key: current.get(key) for key in ("status", "stage", "verdict", "time", "batch", "source")}
                        | {"id": identifier, "attempts": len(runs), "family": task.get("family", ""),
                           "physics": "、".join(task.get("physics", []))})
    group = {"进行中": 0, "受阻": 1, "已完成": 2, "待完成": 3}
    overview.sort(key=lambda row: (group[row["status"]], -(row["time"] or 0), row["id"]))
    results.sort(key=lambda row: (-(row["time"] or 0), row["id"]))
    return {"dataset": config["dataset"], "catalog": catalog.as_uri(), "updated": excel_time(datetime.now(timezone.utc)),
            "overview": overview, "results": results, "unbound_ledgers": unbound_ledgers}


@contextmanager
def runtime_package(directory, node_modules):
    link = directory / "node_modules"
    if os.name == "nt":
        env = os.environ | {"SW_TRACKER_JUNCTION": str(link), "SW_TRACKER_MODULES": str(node_modules)}
        run_checked(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path $env:SW_TRACKER_JUNCTION "
                     "-Target $env:SW_TRACKER_MODULES | Out-Null"], env=env)
    else:
        link.symlink_to(node_modules, target_is_directory=True)
    try:
        yield
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


def run_checked(args, **kwargs):
    try:
        run = subprocess.run(args, capture_output=True, encoding="utf-8", errors="replace", timeout=120, **kwargs)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"Excel builder timed out: {Path(args[0]).name}") from error
    if run.returncode:
        raise RuntimeError((run.stderr or run.stdout).strip()[-2000:] or f"Excel builder exited {run.returncode}")


def attach_sources(workbook, model):
    links = [
        [("B5", model["catalog"]), *((f"H{row}", record["source"])
          for row, record in enumerate(model["overview"], 12) if record["batch"])],
        [(f"U{row}", record["source"]) for row, record in enumerate(model["results"], 7)],
    ]
    if model.get("source_records"):
        links.append([(f"B{row}", record["source"]) for row, record in enumerate(model["source_records"], 7)])
    staged = workbook.with_name("linked.xlsx")
    with ZipFile(workbook) as source, ZipFile(staged, "w", ZIP_DEFLATED) as output:
        names = set(source.namelist())
        parts = {}
        for index, citations in enumerate(links, 1):
            if not citations:
                continue
            path = f"xl/worksheets/sheet{index}.xml"
            rels = f"xl/worksheets/_rels/sheet{index}.xml.rels"
            root = (ElementTree.fromstring(source.read(rels)) if rels in names
                    else ElementTree.Element(f"{{{PACKAGE_REL}}}Relationships"))
            xml = source.read(path).decode("utf-8")
            prefix = re.search(r"<([\w]+:)?worksheet\b", xml).group(1) or ""
            require(not re.search(r"<(?:\w+:)?hyperlinks\b", xml), "Unexpected existing source hyperlinks")
            children = []
            for cell, uri in citations:
                identifier = f"rIdExperiment{cell}"
                ElementTree.SubElement(root, f"{{{PACKAGE_REL}}}Relationship", Id=identifier,
                                       Type=OFFICE_REL + "/hyperlink", Target=uri, TargetMode="External")
                children.append(f"<{prefix}hyperlink ref={quoteattr(cell)} r:id={quoteattr(identifier)}/>")
            element = f'<{prefix}hyperlinks xmlns:r="{OFFICE_REL}">' + "".join(children) + f"</{prefix}hyperlinks>"
            marker = re.search(rf"<{prefix}(?:printOptions|pageMargins|pageSetup|headerFooter|rowBreaks|colBreaks|"
                               rf"customProperties|cellWatches|ignoredErrors|smartTags|drawing|legacyDrawing|"
                               rf"legacyDrawingHF|picture|oleObjects|controls|webPublishItems|tableParts|extLst)\b"
                               rf"|</{prefix}worksheet>", xml)
            require(marker is not None, f"No insertion point for hyperlinks in {path}")
            parts[path] = (xml[:marker.start()] + element + xml[marker.start():]).encode("utf-8")
            parts[rels] = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
        for entry in source.infolist():
            output.writestr(entry, parts.pop(entry.filename) if entry.filename in parts else source.read(entry))
        for name, content in parts.items():
            output.writestr(name, content)
    os.replace(staged, workbook)


def build(config, model, destination, previews):
    runtime = config["runtime"]
    formatter_path = Path(runtime["spreadsheet_tools"]) / "set_default_font.py"
    require(formatter_path.is_file(),
            f"Workbook formatter is unavailable at {formatter_path}. Set runtime.spreadsheet_tools to the installed container_tools directory.")
    with TemporaryDirectory(prefix="sw-experiment-book-") as directory:
        temp = Path(directory)
        builder = temp / "build_workbook.mjs"
        shutil.copyfile(Path(__file__).with_name(builder.name), builder)
        model_path = temp / "experiments.json"
        model_path.write_text(json.dumps(model, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        with runtime_package(temp, Path(runtime["node_modules"]).resolve(strict=True)):
            run_checked([runtime["node"], str(builder), str(model_path), str(destination), *([str(previews)] if previews else [])])
        # The POSIX permission-copy step is unnecessary for the fresh Windows staging file.
        formatter = [str(formatter_path)]
        if os.name == "nt":
            formatter = ["-c", "import os, runpy, sys; path = sys.argv.pop(1); "
                         "os.fchmod = getattr(os, 'fchmod', lambda fd, mode: None); "
                         "runpy.run_path(path, run_name='__main__')", *formatter]
        prints = ["--print-output", "算例总览", "--print-support", "实验结果"]
        if model.get("source_records"):
            prints.extend(["--print-support", "发布证据"])
        run_checked([runtime["python"], *formatter, str(destination), "--middle", *prints])
    attach_sources(destination, model)
    with ZipFile(destination) as workbook:
        require(workbook.testzip() is None, "The staged Excel workbook failed its ZIP integrity check")


def refresh(config_path, *, force=False, previews=None):
    config_path = config_path.resolve(strict=True)
    root = config_path.parent
    stamp = root / ".experiment-tracker-revision"
    with file_lock(root / ".experiment-tracker.lock"):
        settings = config_path.read_bytes()
        config = json.loads(settings.decode("utf-8-sig"))
        outfile = (root / config["workbook"]).resolve()
        outfile.parent.mkdir(parents=True, exist_ok=True)
        catalog = (root / config["catalog"]).resolve(strict=True)
        history = [(row, (root / row["path"]).resolve(strict=True)) for row in config.get("historical", [])]
        if config.get("source_root"):
            config["source_root"] = (root / config["source_root"]).resolve(strict=True)
        config["legacy_release_bindings"] = {
            (root / path).resolve(): binding | {"source_root": (root / binding["source_root"]).resolve()}
            for path, binding in config.get("legacy_release_bindings", {}).items()
        }
        if "batch_ledgers" in config:
            ledgers = sorted({(root / name).resolve(strict=True) for name in config["batch_ledgers"]})
        else:
            ledgers = sorted(path.resolve(strict=True) for path in root.glob("*/batch.json"))
        sources = {path: path.read_bytes() for path in [catalog, *ledgers, *(path for _, path in history)]}
        register = None
        if config.get("source_register"):
            register = (root / config["source_register"]).resolve(strict=True)
            sources[register] = register.read_bytes()
        model = collect(config, catalog, sources, history, ledgers, history_root=root)
        if register is not None:
            model["source_records"] = json.loads(sources[register].decode("utf-8-sig"))["records"]
        signature = sha256(settings)
        for script in (Path(__file__), Path(__file__).with_name("build_workbook.mjs")):
            signature.update(sha256(script.read_bytes()).digest())
        for path, data in sorted(sources.items()):
            signature.update(os.fsencode(path))
            signature.update(sha256(data).digest())
        # Collection rechecks the pinned receipts even when the ledgers are byte-identical.
        inputs = {key: value for key, value in model.items() if key != "updated"}
        signature.update(json.dumps(inputs, sort_keys=True, allow_nan=False).encode("utf-8"))
        revision = signature.hexdigest()
        if not force and previews is None and outfile.is_file() and stamp.is_file() and stamp.read_text() == revision:
            return None
        with TemporaryDirectory(prefix=".tracker-", dir=outfile.parent) as directory:
            staged = Path(directory) / outfile.name
            build(config, model, staged, previews)
            try:
                os.replace(staged, outfile)
            except PermissionError as error:
                raise PermissionError(f"无法替换 Excel，请检查文件是否正被占用：{outfile}") from error
        stamp.write_text(revision, encoding="ascii")
    return {"status": "updated", "path": outfile.as_posix(), "cases": len(model["overview"]),
            "result_rows": len(model["results"]), "unbound_ledgers": model["unbound_ledgers"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--force", action="store_true", help="Rebuild even when the source revision is current")
    parser.add_argument("--previews", type=Path)
    options = parser.parse_args()
    try:
        print(json.dumps(refresh(options.config, force=options.force, previews=options.previews)
                         or {"status": "current"}, ensure_ascii=False))
    except (KeyError, OSError, TypeError, ValueError, RuntimeError) as error:
        print(f"Experiment workbook refresh failed: {error}", file=sys.stderr)
        sys.exit(2)
