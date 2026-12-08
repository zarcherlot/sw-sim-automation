"""Compute a finite-rotation pure-bending control for a rectangular cantilever.

The inputs use one consistent length/force system. The tensile engineering
curve is piecewise linear and mirrored in compression. The output is a
section/centerline calculation for the sign convention of the supplied moment.
"""
import argparse
from hashlib import sha256
import json
import math
from pathlib import Path

from scipy.optimize import brentq


CURRENT_COUPLE = "current_couple"
FIXED_TRACTION = "fixed_direction_traction"
INVERSE_ROOT_THREE = 1 / math.sqrt(3)


def finite_number(number, label, *, positive=False):
    if type(number) not in (float, int) or not math.isfinite(number) or (positive and number <= 0):
        raise ValueError(f"{label} requires a finite {'positive ' if positive else ''}number")
    return float(number)


def stress_segments(points):
    """Return stress and strain-energy coefficients over each tensile segment."""
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError("Provide at least two [strain, stress] points")
    validated = []
    for item in points:
        if not isinstance(item, list) or len(item) != 2:
            raise ValueError("Each curve point must be [strain, stress]")
        validated.append(tuple(finite_number(value, "Curve data") for value in item))
    if validated[0] != (0., 0.):
        raise ValueError("The curve must start at zero strain and stress")

    segments = []
    energy = 0.
    for (lower, stress), (upper, next_stress) in zip(validated, validated[1:]):
        if upper <= lower or next_stress <= stress:
            raise ValueError("Strain and stress must both increase at each curve point")
        tangent = finite_number((next_stress - stress) / (upper - lower), "Material tangent", positive=True)
        segments.append((lower, upper, stress, tangent, energy))
        energy = finite_number(energy + .5 * (next_stress + stress) * (upper - lower), "Curve energy")
    return segments


def section_integrals(segments, outer_strain, half_depth, width):
    """Integrate stress moment and strain energy per length on the symmetric cross section."""
    if outer_strain == 0:
        return 0., 0.
    bending_terms, energy_terms = [], []
    for start, end, stress0, tangent, energy0 in segments:
        if start >= outer_strain:
            break
        low, high = start / outer_strain, min(end, outer_strain) / outer_strain
        mid = (low + high) / 2
        half = (high - low) / 2
        # Inside a segment both integrands have degree at most two.
        for depth_fraction in (mid - half * INVERSE_ROOT_THREE, mid + half * INVERSE_ROOT_THREE):
            delta = outer_strain * depth_fraction - start
            stress = stress0 + tangent * delta
            density = energy0 + delta * (stress0 + .5 * tangent * delta)
            bending_terms.append(half * stress * depth_fraction)
            energy_terms.append(half * density)
    return (2 * width * half_depth**2 * math.fsum(bending_terms),
            2 * width * half_depth * math.fsum(energy_terms))


def axial_change_ratio(rotation):
    if abs(rotation) < 1e-3:
        squared = rotation**2
        return squared * (-1/6 + squared/120)
    return math.sin(rotation) / rotation - 1


def solve_load(length, width, half_depth, segments, moment, mode):
    ratio = length / half_depth
    magnitude = abs(moment)
    strain_limit = min(segments[-1][1], math.nextafter(1., 0.))
    if mode == FIXED_TRACTION:
        strain_limit = min(strain_limit, math.pi / (2 * ratio))

    def current_factor(strain):
        return math.cos(strain * ratio) if mode == FIXED_TRACTION else 1.

    def residual(strain):
        internal, _ = section_integrals(segments, strain, half_depth, width)
        return internal - magnitude * current_factor(strain)

    if not magnitude:
        outer = 0.
    else:
        at_limit = residual(strain_limit)
        if at_limit < -8 * math.ulp(magnitude):
            raise ValueError("Requested moment exceeds the supplied strain range on the selected bending branch")
        outer = strain_limit if at_limit <= 0 else brentq(
            residual, 0., strain_limit, xtol=math.ulp(0.), rtol=8*math.ulp(1.))

    rotation = math.copysign(outer * ratio, moment)
    transverse = 2 * length * math.sin(rotation / 2)**2 / rotation if rotation else 0.
    internal, energy_per_length = section_integrals(segments, outer, half_depth, width)
    signed_internal = math.copysign(internal, moment)
    applied_at_current_end = moment * current_factor(outer)
    initial_branch_strain = segments[0][1]
    return {
        "moment": moment, "moment_mode": mode, "current_applied_moment": applied_at_current_end,
        "section_moment": signed_internal, "moment_balance_residual": signed_internal - applied_at_current_end,
        "curvature": rotation / length, "end_rotation_rad": rotation, "outer_strain_magnitude": outer,
        "fraction_beyond_first_segment_of_depth": max(0., outer-initial_branch_strain)/outer if outer else 0.,
        "tip_transverse_displacement": transverse,
        "small_rotation_tip_transverse_displacement_at_same_curvature": .5 * length * rotation,
        "tip_axial_change": length * axial_change_ratio(rotation),
        "strain_energy": length * energy_per_length,
    }


def calculate(request):
    if not isinstance(request, dict) or request.get("schema_version") != 1:
        raise ValueError("Expected a version-1 section request")
    length_unit, force_unit = request.get("length_unit"), request.get("force_unit")
    if any(not isinstance(unit, str) or not unit.strip() for unit in (length_unit, force_unit)):
        raise ValueError("Specify the consistent length and force units")
    length, width, depth = (finite_number(request.get(key), key, positive=True)
                            for key in ("length", "width", "depth"))
    segments = stress_segments(request.get("stress_strain"))
    loads = request.get("loads")
    if not isinstance(loads, list) or not loads:
        raise ValueError("Provide at least one uniquely named end moment")
    names = set()
    entries = []
    for load in loads:
        if not isinstance(load, dict):
            raise ValueError("Each load must name one moment and application mode")
        name, mode = load.get("id"), load.get("mode")
        if not isinstance(name, str) or not name.strip() or name in names or mode not in (CURRENT_COUPLE,FIXED_TRACTION):
            raise ValueError("Each moment needs a unique id and a supported application mode")
        names.add(name)
        moment = finite_number(load.get("moment"), "End moment")
        entries.append({"id": name, **solve_load(length, width, depth/2, segments, moment, mode)})
    return {
        "schema_version": 1, "scope": "rectangular_cantilever_section_control",
        "length_unit": length_unit, "force_unit": force_unit, "length": length, "width": width, "depth": depth,
        "curve_stress_unit": f"{force_unit}/{length_unit}^2",
        "stress_strain": request["stress_strain"], "segment_tangents": [segment[3] for segment in segments],
        "results": entries,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        raw = args.request.read_bytes()
        result = calculate(json.loads(raw))
        result["request_sha256"] = sha256(raw).hexdigest()
        payload = json.dumps(result, indent=2, allow_nan=False)
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload + "\n")
    except (OSError, ValueError, OverflowError) as error:
        parser.exit(2, f"Section control failed: {error}\n")


if __name__ == "__main__":
    main()
