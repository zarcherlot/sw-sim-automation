"""Validate named comparisons and derive their numerical conclusions."""

from decimal import Decimal
import re

from point_reference import finite, point_comparison, specified_text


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


def flat_metric_status(row, report_has_reference, physical):
    status = row.get("numerical_status") or row.get("status")
    if "numerical_status" in row:
        require(status in STATUSES, "Unsupported metric conclusion")
    if status == "indeterminate" or not physical:
        return "indeterminate"
    actual = first_number(*(row.get(key) for key in ("value", "solidworks_value", "solidworks_mm",
                          "native_max_displacement_mm", "actual_value", "native_value")))
    reference = row.get("reference")
    target = first_number(row.get("reference_value"), row.get("reference_mm"), row.get("published_value"),
                          reference.get("value") if isinstance(reference, dict) else reference)
    tolerance = row.get("tol") or row.get("published_tolerance")
    if isinstance(reference, dict):
        tolerance = reference.get("tol", tolerance)
    tolerance = tolerance if isinstance(tolerance, dict) else {}
    absolute = first_number(row.get("absolute_tolerance"), row.get("absolute_tolerance_mm"), row.get("tolerance_mm"),
                            tolerance.get("value") if tolerance.get("kind") == "abs" else None)
    relative = first_number(row.get("relative_tolerance"),
                            tolerance.get("value") if tolerance.get("kind") == "rel" else None)
    evidence = (actual is not None and target is not None and specified_text(row.get("unit")) and
                row.get("reference_unit") in (None, row.get("unit")) and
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
    within = abs(Decimal(str(actual)) - Decimal(str(target))) <= max(absolute, relative * abs(Decimal(str(scale))))
    calculated = "met" if within else "unmet"
    require(status not in STATUSES or status == calculated, "Metric conclusion differs from the values and tolerance")
    for field in ("within_tolerance", "within_published_relative_tolerance"):
        require(row.get(field) is None or row[field] is within, "Metric tolerance flag differs from the values and tolerance")
    return calculated


def validate_comparison(report, proof=None, *, status_key="numerical_status"):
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
    statuses = {row["numerical_status"] for _, row in checked}
    derived = "unmet" if "unmet" in statuses else "met" if statuses == {"met"} else "indeterminate"
    require(status == derived, "Comparison conclusion differs from the verified metric results")
    return derived, checked
