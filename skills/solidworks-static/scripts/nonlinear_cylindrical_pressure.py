"""Displacement-controlled shallow cylindrical panel under uniform dead pressure."""

import argparse
import json
from pathlib import Path

import numpy as np
import scipy
from scipy.linalg import null_space, solve
from scipy.optimize import brentq

from nonlinear_flat_plate import RectangularPlate


MAX_HALF_OPENING_RAD = 0.25


def _trace_panel(plate, depths, thickness, pressure_scale, energy_scale):
    center = plate.center
    prescribed_mode = center / (center @ center)
    free_modes = null_space(center[None, :], check_finite=False)

    def equilibrium(depth, displacement, pressure):
        target = -depth / thickness
        w = displacement + prescribed_mode * (target - center @ displacement)
        for count in range(31):
            residual, energy, u, tangent = plate.state(w, pressure, tangent=True)
            norm = float(np.linalg.norm(residual, ord=np.inf))
            jacobian = np.column_stack((tangent @ free_modes, -plate.pressure_load))
            if norm <= 2e-10 * max(1., abs(pressure) * np.linalg.norm(plate.pressure_load, ord=np.inf)):
                slope = solve(jacobian, tangent @ prescribed_mode / thickness, check_finite=False)[-1]
                return w, pressure, u, energy, slope, norm, count
            direction = solve(jacobian, -residual, check_finite=False)
            update = free_modes @ direction[:-1]
            for cut in range(16):
                fraction = 0.5**cut
                next_w = w + fraction * update
                next_pressure = pressure + fraction * direction[-1]
                next_residual = plate.state(next_w, next_pressure)[0]
                if np.linalg.norm(next_residual, ord=np.inf) < norm:
                    w, pressure = next_w, next_pressure
                    break
            else:
                raise ArithmeticError(f"Displacement-control line search failed at {depth:g} mm inward")
        raise ArithmeticError(f"Displacement-control equilibrium did not converge at {depth:g} mm inward")

    solutions = []
    records = []
    work = 0.
    previous_pressure = previous_volume = 0.
    for index, depth in enumerate(depths):
        if index >= 2:
            last_w, last_q = solutions[-1][:2]
            earlier_w, earlier_q = solutions[-2][:2]
            ratio = (depth - depths[index-1]) / (depths[index-1] - depths[index-2])
            guess_w = last_w + ratio * (last_w - earlier_w)
            guess_q = last_q + ratio * (last_q - earlier_q)
        elif index == 1:
            guess_w, guess_q = solutions[-1][:2]
        else:
            guess_w, guess_q = np.zeros(len(center)), 0.
        current = equilibrium(depth, guess_w, guess_q)
        solutions.append(current)
        w, qbar, _, terms, slope, residual, iterations = current
        # Integrate p dV in dimensionless form and convert to N mm.
        volume = float(plate.pressure_load @ w)
        work += 0.5 * (qbar + previous_pressure) * (volume - previous_volume) * energy_scale
        previous_pressure, previous_volume = qbar, volume
        bending, membrane = terms[:2] * energy_scale
        records.append({
            "inward_center_mm": float(depth), "radial_center_mm": -float(depth),
            "pressure_radial_pa": float(qbar * pressure_scale),
            "pressure_inward_pa": float(-qbar * pressure_scale),
            "inward_pressure_slope_pa_per_mm": float(-slope * pressure_scale),
            "bending_energy_n_mm": float(bending), "membrane_energy_n_mm": float(membrane),
            "work_n_mm": float(work), "generalized_residual_inf_n": float(residual * energy_scale / thickness),
            "newton_iterations": iterations,
        })
    folds = []
    zero_slopes = [i for i, row in enumerate(records) if row["inward_pressure_slope_pa_per_mm"] == 0.]
    for index, (first, second) in enumerate(zip(records, records[1:])):
        first_slope = first["inward_pressure_slope_pa_per_mm"]
        second_slope = second["inward_pressure_slope_pa_per_mm"]
        if first_slope * second_slope >= 0:
            continue
        low, high = depths[index:index+2]
        w0, p0 = solutions[index][:2]
        w1, p1 = solutions[index+1][:2]
        def bracket_state(depth):
            weight = (depth - low) / (high - low)
            return equilibrium(depth, w0 + weight * (w1 - w0), p0 + weight * (p1 - p0))
        at_fold = brentq(lambda depth: bracket_state(depth)[4], low, high, xtol=1e-8)
        _, qbar, _, _, slope, residual, _ = bracket_state(at_fold)
        folds.append({
            "kind": "maximum" if first_slope > 0 else "minimum",
            "inward_center_mm": float(at_fold), "pressure_inward_pa": float(-qbar * pressure_scale),
            "inward_pressure_slope_pa_per_mm": float(-slope * pressure_scale),
            "generalized_residual_inf_n": float(residual * energy_scale / thickness),
            "bracket_rows": [index, index+1],
            "bracket_inward_mm": [float(low), float(high)],
        })
    for index in zero_slopes:
        if not 0 < index < len(records)-1:
            continue
        before, after = (records[j]["inward_pressure_slope_pa_per_mm"] for j in (index-1, index+1))
        if before * after < 0:
            folds.append({
                "kind": "maximum" if before > 0 else "minimum",
                **{name: records[index][name] for name in (
                    "inward_center_mm", "pressure_inward_pa", "inward_pressure_slope_pa_per_mm",
                    "generalized_residual_inf_n",
                )},
                "bracket_rows": [index-1, index+1],
                "bracket_inward_mm": [float(depths[index-1]), float(depths[index+1])],
            })
    folds.sort(key=lambda row: row["inward_center_mm"])
    return records, folds, solutions[-1]


def solve_panel(circumferential_half_arc_mm, axial_half_span_mm, radius_mm, thickness_mm,
                young_mpa, poisson, inward_center_mm, modes=6, quadrature=None):
    """Trace the doubly symmetric branch on a quarter of a fully clamped panel."""
    a, b, radius, h, young, nu = np.asarray([
        circumferential_half_arc_mm, axial_half_span_mm, radius_mm, thickness_mm, young_mpa, poisson,
    ], dtype=float)
    if not np.all(np.isfinite([a,b,radius,h,young,nu])) or min(a,b,radius,h,young) <= 0 or not -1 < nu < .5:
        raise ValueError("Positive finite dimensions and modulus and -1 < poisson < 0.5 are required")
    half_opening = a / radius
    if half_opening > MAX_HALF_OPENING_RAD:
        raise ValueError(f"Shallow cylindrical panel half-opening a/R must be at most {MAX_HALF_OPENING_RAD:g} rad")
    if type(modes) is not int or modes < 1:
        raise ValueError("modes must be a positive integer")
    if quadrature is None:
        quadrature = max(32, 4*modes+5)
    if type(quadrature) is not int or quadrature < 4*modes+5:
        raise ValueError("Use at least 4*modes+5 Gauss points per axis")
    depths = np.asarray(inward_center_mm, dtype=float)
    if (depths.ndim != 1 or len(depths) < 2 or not np.all(np.isfinite(depths))
            or depths[0] != 0 or np.any(np.diff(depths) <= 0)):
        raise ValueError("inward_center_mm requires at least two strictly increasing finite values starting at zero")

    bending = young * h**3 / (12 * (1 - nu**2))
    pressure_scale = float(1e6 * bending * h / a**4)
    energy_scale = float(bending * h**2 * b / a**3)
    plate = RectangularPlate(modes, quadrature, nu, a / b, "locked", "clamped",
                             circumferential_strain_coefficient=a**2 / (radius*h))
    records, folds, last_state = _trace_panel(plate, depths, h, pressure_scale, energy_scale)
    w, _, u = last_state[:3]
    internal_energy = np.array([row["bending_energy_n_mm"] + row["membrane_energy_n_mm"] for row in records])
    work = np.array([row["work_n_mm"] for row in records])
    return {
        "schema_version": 1,
        "source": "Independent shallow cylindrical shell reconstruction",
        "model": {
            "circumferential_half_arc_mm": float(a), "axial_half_span_mm": float(b), "radius_mm": float(radius),
            "half_opening_rad": float(half_opening), "max_half_opening_rad": MAX_HALF_OPENING_RAD,
            "thickness_mm": float(h), "young_mpa": float(young),
            "poisson": float(nu), "modes_per_axis": modes, "gauss_points_per_axis": quadrature,
            "boundary": "Fully clamped full perimeter with two mirror cuts",
            "load": "Uniform dead pressure on the undeformed normal of the midsurface",
            "sign": "Positive radial displacement and pressure are outward",
        },
        "path": records, "folds_bracketed_by_sampled_tangents": folds,
        "maximum_work_gap_over_maximum_energy": float(np.max(abs(work - internal_energy)) / max(internal_energy)),
        "maximum_generalized_residual_inf_n": max(row["generalized_residual_inf_n"] for row in records),
        "last_load_physical_edges": plate.edge_fields(w, u, h, a, b, young, nu),
        "numpy_version": np.__version__, "scipy_version": scipy.__version__,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_json", type=Path)
    parser.add_argument("output_json", type=Path)
    args = parser.parse_args()
    specification = json.loads(args.input_json.read_text(encoding="utf-8-sig"))
    model = solve_panel(**specification)
    encoded = json.dumps(model, indent=2, allow_nan=False)
    with args.output_json.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(encoded + "\n")


if __name__ == "__main__":
    main()
