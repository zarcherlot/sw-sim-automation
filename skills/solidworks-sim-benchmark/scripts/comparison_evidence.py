"""Validate named comparisons and derive their numerical conclusions."""

from decimal import Decimal
import re
import json

from point_reference import UNITS, finite, point_comparison, specified_text, unit_value


STATUSES = ("met", "unmet", "indeterminate")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value) is not None


def comparison_metrics(report, *, allow_incomplete=False):
    rows = report.get("metrics", {})
    if isinstance(rows, dict) and rows:
        metrics = list(rows.items())
    elif isinstance(rows, list) and rows:
        require(allow_incomplete or all(isinstance(row, dict) for row in rows), "Expected metric objects")
        metrics = [(row.get("key") or row.get("metric") or row.get("name"), row)
                   for row in rows if isinstance(row, dict)]
    else:
        require(allow_incomplete or rows == {} or rows == [], "Expected named comparison metrics")
        descriptor = report.get("metric")
        metrics = []
        if isinstance(descriptor, str):
            metrics = [(descriptor, report)]
        elif isinstance(descriptor, dict) and descriptor.get("key"):
            metrics = [(descriptor["key"], descriptor | report)]
    if allow_incomplete:
        return [(key, row) for key, row in metrics if specified_text(key) and isinstance(row, dict)]
    seen = set()
    for key, row in metrics:
        require(specified_text(key) and isinstance(row, dict), "Expected named metric objects")
        study = row.get("study_id")
        require((study is None or specified_text(study)) and (study, key) not in seen,
                f"Invalid or repeated comparison metric {key}")
        seen.add((study, key))
    return metrics


def has_reference_source(record):
    evidence = record.get("source_evidence")
    if isinstance(evidence, list) and any(isinstance(item, dict) and specified_text(item.get("path")) and
                                         is_digest(item.get("sha256")) for item in evidence):
        return True
    # Archived publisher reports name their source table, file or evidence in these fields.
    for name in ("reference", "reference_evidence", "reference_source", "reference_sources",
                 "reference_provenance", "published_reference", "published_source", "published_provenance",
                 "official_reference", "publication_evidence", "source_table", "metric_source", "sources", "source"):
        value = record.get(name)
        if name == "reference" and isinstance(value, dict):
            value = {key: field for key, field in value.items() if key not in {"value", "unit", "tol", "tolerance"}}
        if specified_text(value) or (isinstance(value, (dict, list)) and value):
            return True
    return False


def first_number(*values):
    return next((value for value in values if finite(value)), None)


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Repeated JSON key")
    return result


def flat_fields(row):
    def one(*items):
        values = [item for item in items if item is not None]
        require(all(finite(item) and item == values[0] for item in values), "Conflicting or invalid numeric aliases")
        return values[0] if values else None

    actual = one(*(row.get(k) for k in ("value", "solidworks_value", "solidworks_mm",
                  "native_max_displacement_mm", "actual_value", "native_value")))
    nested = row.get("reference")
    ref = nested if isinstance(nested, dict) else {}
    target = one(row.get("reference_value"), row.get("reference_mm"), row.get("published_value"),
                 ref.get("value"), nested if finite(nested) else None)
    unit = row.get("unit")
    target_unit = ref.get("unit", row.get("reference_unit", unit))
    require(row.get("reference_unit", target_unit) == target_unit, "Conflicting reference units")
    require("reference_mm" not in row or target_unit == "mm", "Conflicting reference_mm unit")
    require(unit == "mm" or not any(k.endswith("_mm") for k in row if k in
            ("solidworks_mm", "native_max_displacement_mm", "absolute_tolerance_mm", "tolerance_mm")),
            "Conflicting millimetre units")
    absolute = one(row.get("absolute_tolerance"), row.get("absolute_tolerance_mm"), row.get("tolerance_mm"))
    relative = one(row.get("relative_tolerance"))
    for item in (row.get("tol"), row.get("tolerance"), row.get("published_tolerance"),
                 ref.get("tol"), ref.get("tolerance")):
        if isinstance(item, dict):
            require(item.get("unit", unit) == unit, "Conflicting tolerance units")
            absolute = one(absolute, item.get("absolute"), item.get("value") if item.get("kind") == "abs" else None)
            relative = one(relative, item.get("relative"), item.get("value") if item.get("kind") == "rel" else None)
    return actual, target, absolute, relative, unit, target_unit


def flat_metric_status(row, report_has_reference, physical):
    status = row.get("numerical_status") or row.get("status")
    if "numerical_status" in row:
        require(status in STATUSES, "Unsupported metric conclusion")
    if status == "indeterminate" or not physical:
        return "indeterminate"
    actual, target, absolute, relative, unit, target_unit = flat_fields(row)
    quantity = row.get("quantity")
    if unit != target_unit:
        candidates = [key for key, units in UNITS.items() if unit in units and target_unit in units]
        if quantity is None and len(candidates) == 1:
            quantity = candidates[0]
        require(quantity in candidates, "Ambiguous or incompatible units")
    if quantity is not None:
        require(quantity in UNITS and unit in UNITS[quantity], "Unknown quantity or unit")
    evidence = (actual is not None and target is not None and specified_text(row.get("unit")) and
                specified_text(target_unit) and
                (absolute is not None or relative is not None) and
                (report_has_reference or has_reference_source(row)) and
                row.get("pairable") is not False and row.get("numerically_valid") is not False and
                row.get("difference_kind") != "descriptive")
    if not evidence:
        require(status not in ("met", "unmet"), "Decisive metric requires paired values, unit, reference and tolerance")
        return "indeterminate"
    absolute, relative = Decimal(str(absolute or 0)), Decimal(str(relative or 0))
    require(min(absolute, relative) >= 0, "Negative comparison tolerance")
    scale = first_number(row.get("denominator_in_metric_units"), target)
    measured = unit_value(actual, quantity, unit)
    expected = unit_value(target, quantity, target_unit)
    limit = unit_value(absolute, quantity, unit, interval=True)
    denominator = (unit_value(scale, quantity, unit, interval=True)
                   if "denominator_in_metric_units" in row else expected)
    within = abs(measured - expected) <= max(limit, relative * abs(denominator))
    calculated = "met" if within else "unmet"
    require(status not in STATUSES or status == calculated, "Metric conclusion differs from the values and tolerance")
    for field in ("within_tolerance", "within_published_relative_tolerance"):
        require(row.get(field) is None or row[field] is within, "Metric tolerance flag differs from the values and tolerance")
    return calculated


def replay_metrics(report, proof, package, metrics):
    """Only the coordinator's two inputs supply values, scope and tolerances."""
    observed = proof.get("observations")
    reference = package.get("metrics")
    require(type(proof.get("schema_version")) is int and proof["schema_version"] == 1
            and isinstance(observed, dict) and observed and isinstance(reference, dict)
            and isinstance(report.get("metrics"), dict)
            and report["metrics"].keys() == observed.keys() == reference.keys(),
            "Comparison must cover all independently verified observations and references")
    point = ["observation" in row or "comparison" in row for _, row in metrics]
    require(all(point) or not any(point), "Mixed point and flat comparison formats")
    physical = proof.get("physical_checks_passed") is True
    if all(point):
        require(report.get("ok") is True and report.get("physical_checks_passed") is physical and
                "case_result" in report and "case_result_sha256" in report, "Point report lacks seal or checks")
    checked = []
    for key, row in metrics:
        obs, ref = observed[key], reference[key]
        require(isinstance(obs, dict) and isinstance(ref, dict), "Invalid point evidence")
        result = point_comparison(obs if physical else dict(obs, numerically_valid=False), ref)
        if all(point):
            # JSON equality also distinguishes true from 1 and false from 0.
            require(json.dumps(row, sort_keys=True, allow_nan=False) ==
                    json.dumps(result, sort_keys=True, allow_nan=False), f"{key}: modified point receipt")
        else:
            # Narrow, lossless flat import. Richer historic tables require an explicit adapter.
            allowed = {"unit", "value", "actual_value", "native_value", "solidworks_value",
                       "reference_value", "reference_unit", "reference", "relative_tolerance",
                       "absolute_tolerance", "numerical_status", "within_tolerance", "quantity"}
            require(row.keys() <= allowed and ("reference" not in row or
                    isinstance(row["reference"], dict) and row["reference"].keys() <= {"value", "unit"}),
                    "Ambiguous legacy format")
            actual, target, absolute, relative, unit, target_unit = flat_fields(row)
            tol = ref.get("tolerance", {})
            require(unit == target_unit == obs["metric"]["unit"] == ref["metric"]["unit"] and
                    row.get("quantity", obs["metric"]["quantity"]) == obs["metric"]["quantity"] and
                    actual == obs["value"] and target == ref["value"] and
                    (absolute is not None or relative is not None) and
                    (absolute or 0) == tol.get("absolute") and (relative or 0) == tol.get("relative") and
                    row.get("numerical_status", result["compliance"]) == result["compliance"] and
                    row.get("within_tolerance", result["within_reference"]) is result["within_reference"],
                    f"{key}: flat row differs from frozen point inputs")
        checked.append((key, dict(result, numerical_status=result["compliance"])))
    return checked


def validate_comparison(report, proof=None, *, status_key="numerical_status", package=None, archive=False):
    """Return the checked aggregate and each row with its derived status."""
    version = report.get("schema_version", 1)
    require(type(version) is int and version == 1, "Unsupported comparison version")
    status = report.get(status_key)
    require(status in STATUSES and report.get("compliance", status) == status,
            "Invalid or conflicting comparison conclusion")
    require(status == "indeterminate" or (report.get("ok", True) is True and
            report.get("physical_checks_passed", True) is True), "Comparison records unsuccessful checks")
    for field in ("reference_sha256", "published_reference_index_sha256"):
        require(field not in report or is_digest(report[field]), f"Invalid {field} in comparison")
    physical = proof is None or proof.get("physical_checks_passed") is True
    require(physical or status == "indeterminate", "Insufficient physical evidence requires an indeterminate score")
    metrics = comparison_metrics(report)
    if package is not None:
        require(isinstance(proof, dict), "Missing independent observations")
        checked = replay_metrics(report, proof, package, metrics)
        return aggregate(status, checked)
    if not archive:
        require(proof is not None and status == "indeterminate" and not proof.get("observations"),
                "Independent observations and a coordinator-pinned reference package are required")
        return status, [(key, dict(row, numerical_status=status)) for key, row in metrics]
    point_keys = {key for key, row in metrics if "observation" in row or "comparison" in row}
    if point_keys and proof is not None:
        observations = proof.get("observations")
        require(isinstance(observations, dict) and isinstance(report.get("metrics"), dict) and
                point_keys == observations.keys() == report["metrics"].keys() and
                type(proof.get("schema_version")) is int and proof["schema_version"] == 1 and
                report.get("ok") is True and report.get("physical_checks_passed") is physical and
                "case_result" in report and "case_result_sha256" in report,
                "Point comparison must cover the independently verified observations and seal")
    archive_reference = any(field in report for field in ("reference_sha256", "published_reference_index_sha256"))
    archive_reference = archive_reference or has_reference_source(report)
    checked = []
    for key, row in metrics:
        try:
            if "observation" in row or "comparison" in row:
                require(is_digest(report.get("reference_sha256")), "Point comparison requires a reference SHA-256")
                observation, reference = row.get("observation"), row.get("reference")
                require(isinstance(observation, dict) and isinstance(reference, dict), "Point comparison lacks evidence")
                if proof is not None:
                    verified = observations[key]
                    require(isinstance(verified, dict), "Invalid independently verified observation")
                    require(observation == (verified if physical else dict(verified, numerically_valid=False)),
                            "Point observation differs from the independent verification")
                result = point_comparison(observation, reference)
                require(all(field in row and row[field] == result[field] for field in ("compliance", "comparison")) and
                        row.get("within_reference") is result["within_reference"],
                        "Point conclusion differs from the independently paired evidence")
                metric_status = result["compliance"]
                row = row | result
            else:
                if "unit" not in row and key.startswith("max_displacement_") and key.endswith("_mm"):
                    row = dict(row, unit="mm")
                metric_status = flat_metric_status(row, archive_reference, physical)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError(f"{key}: {exc}") from exc
        checked.append((key, dict(row, numerical_status=metric_status)))
    return aggregate(status, checked)


def aggregate(status, checked):
    statuses = {row["numerical_status"] for _, row in checked}
    derived = "unmet" if "unmet" in statuses else "met" if statuses == {"met"} else "indeterminate"
    require(status == derived, "Comparison conclusion differs from the verified metric results")
    return derived, checked
