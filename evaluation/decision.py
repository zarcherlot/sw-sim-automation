"""Inclusive point and uncertainty-band decisions for independently verified metrics."""
from decimal import Decimal, InvalidOperation
import math


def measured(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{name}: expected a finite number")
    return Decimal(str(value))


def bounds(limit):
    if limit is None:
        return None, None
    op = limit["op"]
    if op == "target":
        target = measured(limit["target"], "target")
        absolute = measured(limit["absolute_tolerance"], "absolute tolerance")
        relative = measured(limit["relative_tolerance"], "relative tolerance")
        if min(absolute, relative) < 0:
            raise ValueError("Negative target tolerance")
        tolerance = max(absolute, relative * abs(target))
        return target - tolerance, target + tolerance
    if op not in {"lower", "upper", "range"}:
        raise ValueError(f"Unknown limit operator {op}")
    lower = measured(limit["lower"], "lower limit") if op in {"lower", "range"} else None
    upper = measured(limit["upper"], "upper limit") if op in {"upper", "range"} else None
    if lower is not None and upper is not None and lower > upper:
        raise ValueError("Reversed limits")
    return lower, upper


def decide(limit, value, basis, band=None, *, validity="valid", reason="EVIDENCE_MISSING"):
    decision = dict(validity=validity, compliance="not_evaluated", reason_code=reason,
                    nominal_margin=None, nominal_gap=None)
    if validity != "valid":
        return decision
    if basis not in {"point", "band"}:
        raise ValueError(f"Unknown decision basis {basis}")
    q = measured(value, "verified nominal value")
    lower, upper = bounds(limit)
    if limit is None:
        return dict(decision, compliance="not_requested", reason_code="NO_LIMIT")
    lo = hi = q
    if basis == "band":
        if band is None:
            return dict(decision, validity="insufficient", reason_code="BAND_MISSING")
        try:
            lo, hi = (measured(edge, "band endpoint") for edge in band)
            if not lo <= q <= hi:
                raise ValueError("Band does not contain the nominal value")
        except (ValueError, TypeError, InvalidOperation):
            return dict(decision, validity="invalid", reason_code="INVALID_BAND")
    margin = min(edge for edge in (q - lower if lower is not None else None,
                                  upper - q if upper is not None else None) if edge is not None)
    outside = (lower is not None and hi < lower) or (upper is not None and lo > upper)
    inside = (lower is None or lo >= lower) and (upper is None or hi <= upper)
    compliance, reason = ("unmet", "OUTSIDE_LIMIT") if outside else (
        ("met", "WITHIN_LIMIT") if inside else ("indeterminate", "BAND_CROSSES_LIMIT"))
    return dict(decision, compliance=compliance, reason_code=reason,
                nominal_margin=float(margin), nominal_gap=float(max(0, -margin)))


def matches_metric(expected, actual):
    fields = {"quantity","region_ref","frame","aggregation","sampling","unit"}
    if not fields <= expected.keys() or any(not isinstance(expected[key],str) or not expected[key] for key in fields):
        return False
    actual = dict(actual)
    region = actual.get("region")
    if region in ("whole_model", {"kind": "whole_model"}):
        actual.setdefault("region_ref", "whole_model")
    expected = dict(expected)
    quantity = expected["quantity"]
    if quantity in {"UX", "UY", "UZ", "URES", "VON", "RFX", "RFY", "RFZ", "RFRES"}:
        expected["quantity"] = ("stress" if quantity == "VON" else
                                "reaction_force" if quantity.startswith("RF") else "displacement")
        expected.setdefault("component", quantity[1:] if quantity in {"UX", "UY", "UZ"} else quantity)
        expected.setdefault("value_mode", "magnitude" if quantity in {"URES", "RFRES", "VON"} else "signed")
        if quantity == "UY" and expected["aggregation"] == "max_downward":
            expected.update(aggregation="min", value_mode="negative_magnitude")
    if expected.get("component") != actual.get("component") or expected.get("value_mode") != actual.get("value_mode"):
        return False
    direction = expected.pop("direction", None)
    measured_direction = actual.get("direction")
    if expected.get("component") == "projection":
        if not isinstance(direction, list) or not isinstance(measured_direction, list) or len(direction) != 3 or len(measured_direction) != 3:
            return False
        if not all(math.isclose(float(measured(x, "direction")), float(measured(y, "measured direction")),
                                rel_tol=1e-9, abs_tol=1e-12) for x, y in zip(direction, measured_direction)):
            return False
    elif direction is not None or measured_direction is not None:
        return False
    return all(actual.get(key) == value for key, value in expected.items())


def action(decision, policy):
    if decision["validity"] != "valid":
        return {"MODEL_MISMATCH": "repair_model", "STALE_RESULT": "recover_run"}.get(
            decision["reason_code"], "collect_evidence")
    compliance = decision["compliance"]
    if compliance in {"met", "not_requested"}:
        return "deliver"
    intent = policy.get("intent", "assess")
    if compliance == "unmet":
        if intent == "benchmark":
            return "audit_reference"
        if intent != "improve":
            return "deliver"
        if policy.get("design_allowed") is not True:
            return "request_input"
    elif policy.get("dominant_uncertainty") != "mesh":
        return "request_input"
    remaining = policy.get("remaining_solves")
    minimum = policy.get("minimum_additional_solves")
    if remaining is not None and (remaining == 0 or (minimum is not None and remaining < minimum)):
        return "stop_budget"
    if policy.get("stalled") is True:
        return "stop_stalled"
    return "revise_design" if compliance == "unmet" else "refine_mesh"
