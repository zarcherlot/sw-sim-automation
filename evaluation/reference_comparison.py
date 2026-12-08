"""Pair a verified observation and an independently sourced point reference."""
from decimal import Decimal, localcontext
import math
import re


SCOPE = {
    "model": ("sha256", "configuration", "representation"),
    "load_case": ("analysis_type", "result_step", "material", "restraints", "loads", "connections"),
    "metric": ("quantity", "component", "aggregation", "sampling", "frame", "region", "surface", "value_mode"),
}
# Scale to SI. A unit is only meaningful for its own physical quantity.
UNITS = {
    "displacement": {"m": "1", "mm": "0.001", "in": "0.0254"},
    "stress": {"Pa": "1", "kPa": "1000", "MPa": "1000000", "N/mm^2": "1000000",
               "psi": "6894.757293168361336722673445"},
    "force": {"N": "1", "kN": "1000", "lbf": "4.4482216152605"},
    "moment": {"N·m": "1", "N m": "1", "N*m": "1", "N*mm": "0.001",
               "lbf·in": "0.1129848290276167"},
}


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def specified_text(value):
    return isinstance(value, str) and bool(value.strip())


def _point_values_si(value, unit_scale, reference_value, reference_scale):
    observed = Decimal(str(value)) * Decimal(unit_scale)
    target = Decimal(str(reference_value)) * Decimal(reference_scale)
    delta = observed - target
    relative_error = abs(delta / target) if target else None
    return observed, delta, relative_error


def point_difference(quantity, value, unit, reference_value, reference_unit):
    """Compute a descriptive difference for points already paired by the caller."""
    units = UNITS.get(quantity, {}) if isinstance(quantity, str) else {}
    if not all(isinstance(label, str) and label in units for label in (unit, reference_unit)):
        raise ValueError("Incompatible or missing point units.")
    if not finite(value) or not finite(reference_value):
        raise ValueError("Point values must be finite.")

    with localcontext() as context:
        context.prec = 50
        scale = Decimal(units[reference_unit])
        observed, delta, relative = _point_values_si(value, units[unit], reference_value, scale)
        converted, difference, absolute = (float(item) for item in (observed / scale, delta / scale, abs(delta) / scale))
    relative_error = float(relative) if relative is not None else None
    if not all(finite(item) for item in (converted, difference, absolute)) or (
        relative_error is not None and not finite(relative_error)
    ):
        raise ValueError("Point difference is outside the numerical range.")
    return dict(value=converted, reference_value=reference_value, unit=reference_unit,
                delta=difference, absolute_delta=absolute, relative_error_ratio=relative_error)


def pair_field(actual, reference, field, issue):
    if actual is None or reference is None:
        reason = "missing_scope" if actual is None and reference is None else (
            "missing_observation" if actual is None else "missing_reference")
        issue(field, reason, actual, reference)
    elif field == "model.sha256":
        if not all(isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{64}", v) for v in (actual, reference)):
            issue(field, "invalid_fingerprint", actual, reference)
        elif actual.lower() != reference.lower():
            issue(field, "scope_mismatch", actual, reference)
    elif field == "load_case.result_step":
        if not all(type(v) is int and v > 0 for v in (actual, reference)):
            issue(field, "invalid_step", actual, reference)
        elif actual != reference:
            issue(field, "scope_mismatch", actual, reference)
    elif isinstance(actual, dict) and isinstance(reference, dict):
        if not actual and not reference:
            issue(field, "missing_scope", actual, reference)
        for key in sorted(actual.keys() | reference.keys()):
            pair_field(actual.get(key), reference.get(key), f"{field}.{key}", issue)
    elif isinstance(actual, list) and isinstance(reference, list) and len(actual) == len(reference):
        for index, (item, expected) in enumerate(zip(actual, reference)):
            pair_field(item, expected, f"{field}[{index}]", issue)
    elif finite(actual) and finite(reference):
        if not math.isclose(actual, reference, rel_tol=1e-9, abs_tol=1e-12):
            issue(field, "scope_mismatch", actual, reference)
    elif not (specified_text(actual) and specified_text(reference) and actual == reference
              or type(actual) is type(reference) is bool and actual == reference):
        issue(field, "scope_mismatch", actual, reference)


def point_comparison(observation, reference):
    """Only evaluate deviations after scope, units, numerical validity and tolerance are known."""
    issues = []

    def issue(field, reason, actual=None, expected=None):
        issues.append(dict(field=field, reason=reason, observation=actual, reference=expected))

    for group, required in SCOPE.items():
        actual, expected = observation.get(group), reference.get(group)
        if not isinstance(actual, dict) or not isinstance(expected, dict):
            issue(group, "missing_scope", actual, expected)
            continue
        fields = actual.keys() | expected.keys() | set(required)
        if group == "metric":
            fields.discard("unit")
        for field in sorted(fields):
            pair_field(actual.get(field), expected.get(field), f"{group}.{field}", issue)

    actual_metric = observation.get("metric") or {}
    reference_metric = reference.get("metric") or {}
    if not isinstance(actual_metric, dict):
        actual_metric = {}
    if not isinstance(reference_metric, dict):
        reference_metric = {}
    actual_unit, reference_unit = actual_metric.get("unit"), reference_metric.get("unit")
    quantity = actual_metric.get("quantity")
    units = UNITS.get(quantity, {}) if isinstance(quantity, str) else {}
    if not all(isinstance(unit, str) and unit in units for unit in (actual_unit, reference_unit)):
        issue("metric.unit", "incompatible_or_missing_unit", actual_unit, reference_unit)
    if not finite(observation.get("value")) or observation.get("numerically_valid") is not True:
        issue("observation.value", "numerical_evidence_insufficient")
    if not specified_text(reference.get("source")):
        issue("reference.source", "missing_reference_source")
    value_kind = reference.get("value_kind", "point")
    if value_kind != "point":
        issue("reference.value_kind", "not_point_reference", expected=value_kind)
    if not finite(reference.get("value")):
        issue("reference.value", "missing_or_invalid_target", expected=reference.get("value"))

    tolerance = reference.get("tolerance")
    if not isinstance(tolerance, dict):
        issue("reference.tolerance", "missing_tolerance")
    else:
        if not reference_unit or tolerance.get("unit") != reference_unit:
            issue("reference.tolerance.unit", "tolerance_unit_mismatch", reference_unit, tolerance.get("unit"))
        if not specified_text(tolerance.get("source")):
            issue("reference.tolerance.source", "missing_tolerance_source")
        for key in ("absolute", "relative"):
            value = tolerance.get(key)
            if not finite(value) or value < 0:
                issue(f"reference.tolerance.{key}", "missing_or_invalid_tolerance", expected=value)

    result = dict(compliance="indeterminate", within_reference=None, issues=issues,
                  observation=observation, reference=reference, comparison=None)
    if issues:
        return result

    with localcontext() as context:
        context.prec = 50
        target = Decimal(str(reference["value"]))
        target_scale = Decimal(units[reference_unit])
        observed_si, delta_si, error = _point_values_si(
            observation["value"], units[actual_unit], target, target_scale)
        allowed = max(Decimal(str(tolerance["absolute"])), Decimal(str(tolerance["relative"])) * abs(target))
        margin_si = allowed * target_scale - abs(delta_si)
        values = [float(x) for x in (observed_si / target_scale, delta_si / target_scale, allowed, margin_si / target_scale)]
    relative_error = float(error) if error is not None else None
    if not all(math.isfinite(x) for x in values) or relative_error is not None and not math.isfinite(relative_error):
        issue("comparison", "arithmetic_out_of_range")
        return result
    within = margin_si >= 0
    result.update(compliance="met" if within else "unmet", within_reference=within,
                  comparison=dict(zip(("value", "delta", "allowed_difference", "margin"), values),
                                  target=reference["value"], unit=reference_unit, relative_error_ratio=relative_error))
    return result
