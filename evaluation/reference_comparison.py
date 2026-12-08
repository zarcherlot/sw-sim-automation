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
    "frequency": {"Hz": "1", "kHz": "1000", "MHz": "1000000"},
    "temperature": {"K": "1", "C": "1", "°C": "1", "F": "1", "°F": "1"},
    "temperature_difference": {"K": "1", "C": "1", "°C": "1", "F": "1", "°F": "1"},
    "time": {"s": "1", "ms": "0.001", "min": "60"},
    "power": {"W": "1", "mW": "0.001", "kW": "1000"},
    "heat_flux": {"W/m^2": "1", "W/m²": "1", "W/mm^2": "1000000"},
    "energy": {"J": "1", "mJ": "0.001", "kJ": "1000"},
    "buckling_factor": {"1": "1", "dimensionless": "1"},
    "strain": {"1": "1", "%": "0.01"},
}


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def specified_text(value):
    return isinstance(value, str) and bool(value.strip())


def compatible_units(quantity, unit, reference_unit):
    if not specified_text(quantity) or not specified_text(unit) or not specified_text(reference_unit):
        return False
    units = UNITS.get(quantity)
    # A new quantity can pair in the declared unit without registering a conversion.
    return unit == reference_unit if units is None else unit in units and reference_unit in units


def unit_value(value, quantity, unit, *, from_si=False, interval=False):
    value = Decimal(str(value))
    if quantity in {"temperature", "temperature_difference"}:
        absolute = quantity=="temperature" and not interval
        if unit in {"F", "°F"}:
            offset = Decimal("459.67") if absolute else Decimal(0)
            return value*9/5-offset if from_si else (value+offset)*5/9
        if absolute and unit in {"C","°C"}:
            offset = Decimal("273.15")
            return value-offset if from_si else value+offset
        return value
    scale = Decimal(UNITS.get(quantity, {}).get(unit, "1"))
    return value/scale if from_si else value*scale


def _point_values_si(quantity, value, unit, reference_value, reference_unit):
    observed = unit_value(value,quantity,unit)
    target = unit_value(reference_value,quantity,reference_unit)
    if quantity=="temperature" and min(observed,target)<0:
        raise ValueError("Absolute temperature is below zero kelvin.")
    delta = observed - target
    relative_error = abs(delta / target) if target else None
    return observed, target, delta, relative_error


def point_difference(quantity, value, unit, reference_value, reference_unit):
    """Compute a descriptive difference for points already paired by the caller."""
    if not compatible_units(quantity,unit,reference_unit):
        raise ValueError("Incompatible or missing point units.")
    if not finite(value) or not finite(reference_value):
        raise ValueError("Point values must be finite.")

    with localcontext() as context:
        context.prec = 50
        observed, _, delta, relative = _point_values_si(quantity,value,unit,reference_value,reference_unit)
        converted = float(unit_value(observed,quantity,reference_unit,from_si=True))
        difference = float(unit_value(delta,quantity,reference_unit,from_si=True,interval=True))
        absolute = abs(difference)
    relative_error = float(relative) if relative is not None else None
    if not all(finite(item) for item in (converted, difference, absolute)) or (
        relative_error is not None and not finite(relative_error)
    ):
        raise ValueError("Point difference is outside the numerical range.")
    return dict(value=converted, reference_value=reference_value, unit=reference_unit,
                delta=difference, absolute_delta=absolute, relative_error_ratio=relative_error)


def uses_physical_time(load_case):
    # Analysis labels can use spaces, hyphens, or the usual machine-readable underscores.
    labels = (load_case.get("analysis_type", ""), load_case.get("analysis_subtype", ""))
    words = set(re.findall(r"[a-z]+", " ".join(str(label).lower() for label in labels)))
    if words & {"transient", "impact", "drop"}:
        return True
    if words & {"harmonic", "frequency", "random", "psd", "spectral", "spectrum"}:
        return False
    return ("dynamic" in words or
            ("time" in words and bool(words & {"history", "response", "domain"})) or
            ("response" in words and bool(words & {"step", "curve"})))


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
    elif field == "load_case.time_s":
        if not all(finite(v) for v in (actual, reference)):
            issue(field, "invalid_time", actual, reference)
        elif not math.isclose(actual, reference, rel_tol=0,
                              abs_tol=max(1e-12, 8 * max(math.ulp(actual), math.ulp(reference)))):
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
        if group == "load_case" and (uses_physical_time(actual) or uses_physical_time(expected)):
            fields.add("time_s")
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
    if not compatible_units(quantity,actual_unit,reference_unit):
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
        try:
            observed_si, target_si, delta_si, error = _point_values_si(
                quantity,observation["value"],actual_unit,reference["value"],reference_unit)
        except ValueError as exc:
            issue("comparison", "invalid_physical_value", str(exc))
            return result
        absolute_si = unit_value(tolerance["absolute"],quantity,reference_unit,interval=True)
        allowed_si = max(absolute_si, Decimal(str(tolerance["relative"])) * abs(target_si))
        margin_si = allowed_si - abs(delta_si)
        values = [float(unit_value(observed_si,quantity,reference_unit,from_si=True))] + [
            float(unit_value(x,quantity,reference_unit,from_si=True,interval=True))
            for x in (delta_si,allowed_si,margin_si,abs(target_si))]
    relative_error = float(error) if error is not None else None
    if not all(math.isfinite(x) for x in values) or relative_error is not None and not math.isfinite(relative_error):
        issue("comparison", "arithmetic_out_of_range")
        return result
    within = margin_si >= 0
    result.update(compliance="met" if within else "unmet", within_reference=within,
                  comparison=dict(zip(("value", "delta", "allowed_difference", "margin", "relative_scale_in_reported_units"), values),
                                  target=reference["value"], unit=reference_unit, relative_error_ratio=relative_error))
    return result
