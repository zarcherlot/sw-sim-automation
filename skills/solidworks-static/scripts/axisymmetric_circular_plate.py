"""Axisymmetric small-strain, large-deflection circular thin plate under dead pressure.

Inputs use mm and MPa. The rim is simply supported in bending and can be
radially released or fixed. The regularized Föppl-von Kármán equations
are solved on the continuous axisymmetric branch from zero pressure.
"""
import argparse
import json
from pathlib import Path

import numpy as np
import scipy
from numpy.polynomial.legendre import leggauss
from scipy.integrate import solve_bvp


class CircularPlate:
    """Strong-form collocation in s=(r/R)^2 on a full, simply supported disc."""

    def __init__(self, radius, thickness, young, poisson, radial_edge, direction, initial_nodes, tolerance):
        self.radius = radius
        self.thickness = thickness
        self.young = young
        self.poisson = poisson
        self.radial_edge = radial_edge
        self.direction = direction
        self.tolerance = tolerance
        self.rigidity = 1 / (12 * (1 - poisson**2))
        self.pressure_scale = (radius / thickness)**4 / young
        self.grid = np.linspace(0, 1, initial_nodes)
        self.state = np.zeros((4, initial_nodes))
        self.parameter = 0.0
        self.solution = None
        # f is the slope of w/h divided by r/R, and g = N_r R^2/(E h^3).
        # The second and fourth states remove the regular parts of f' and g'.
        self.singularity = np.diag([0., -2., 0., -2.])
        points, weights = leggauss(96)
        self.integration = ((1 + points) / 2, weights / 2)
        self.end_points, self.end_weights = leggauss(36)

    @property
    def linear_compliance(self):
        return (5 + self.poisson) / (64 * self.rigidity * (1 + self.poisson))

    def physical_state(self, values, parameter):
        f, f_regularized, g, g_regularized = values
        f_prime = f_regularized + (parameter / 2 + g*f) / (8*self.rigidity)
        g_prime = g_regularized - f*f / 16
        return f, f_prime, g, g_prime

    def collocate(self, parameter):
        def equations(s, values):
            f, fp, g, gp = self.physical_state(values, parameter)
            return np.asarray([fp, -(gp*f + g*fp) / (8*self.rigidity), gp, f*fp/8])

        def boundary(center, rim):
            f, fp, g, gp = self.physical_state(rim, parameter)
            # Moment-free rim and either zero radial resultant or zero radial displacement.
            radial = g if self.radial_edge == "released" else (1-self.poisson)*g + 2*gp
            return np.asarray([center[1], center[3], (1+self.poisson)*f + 2*fp, radial])

        guess = self.state
        if self.parameter:
            exponent = 1 if parameter < 0.2 else 1/3
            gain = (parameter / self.parameter)**exponent
            guess = guess * np.asarray([gain, gain, gain**2, gain**2])[:, None]
        answer = solve_bvp(equations, boundary, self.grid, guess, S=self.singularity,
                           tol=self.tolerance, max_nodes=24000)
        if not answer.success:
            raise ArithmeticError(f"Collocation failed at p R^4/(E h^4)={parameter:.9g}: {answer.message}")
        self.grid, self.state = answer.x, answer.y
        self.parameter, self.solution = parameter, answer

    def advance(self, parameter):
        # Limit load jumps while continuing from the flat state.
        while self.parameter < parameter:
            next_parameter = min(parameter, max(1e-4, 2*self.parameter))
            self.collocate(next_parameter)

    def values(self, s):
        if self.solution is None:
            return np.zeros((4, *np.shape(s)))
        return self.solution.sol(s)

    def summarize(self):
        parameter = self.parameter
        s, weights = self.integration
        f, fp, g, gp = self.physical_state(self.values(s), parameter)
        edge_f, edge_fp, edge_g, edge_gp = self.physical_state(self.values(1.), parameter)
        curvature = f + 2*s*fp
        hoop = g + 2*s*gp
        center = -0.5 * float(weights @ f)
        radial_edge = ((1-self.poisson)*edge_g + 2*edge_gp) * self.thickness**2 / self.radius
        membrane = np.pi/2 * float(weights @ (g*g + hoop*hoop - 2*self.poisson*g*hoop))
        bending = np.pi*self.rigidity/2 * float(weights @ (curvature**2 + f*f + 2*self.poisson*curvature*f))
        pressure_work = -np.pi/2 * parameter * float(weights @ (s*f))
        closure = abs(2*bending + 4*membrane - pressure_work) / max(abs(pressure_work), 1e-20)
        force_residual = 0.
        if self.solution is not None:
            derivatives = self.solution.sol(s, 1)
            fpp = derivatives[1] + (derivatives[2]*f + g*derivatives[0]) / (8*self.rigidity)
            residual = 4*self.rigidity*(2*fp + s*fpp) - g*f - parameter/2
            force_residual = np.max(np.abs(residual)) / max(abs(parameter/2), 1e-20)
        return {
            "center_transverse_mm": self.direction * center * self.thickness,
            "center_abs_w_over_h": center,
            "rim_radial_mm": float(radial_edge),
            "rim_radial_membrane_N_per_mm": float(edge_g * self.young * self.thickness**3 / self.radius**2),
            "rim_radial_moment_dimensionless": float((1+self.poisson)*edge_f + 2*edge_fp),
            "max_relative_vertical_equilibrium_residual": float(force_residual),
            "relative_energy_identity_residual": float(closure),
            "dimensionless_bending_energy": bending,
            "dimensionless_membrane_energy": membrane,
            "dimensionless_pressure_work": pressure_work,
            "collocation_nodes": len(self.grid),
        }

    def radial_field(self, samples):
        radius = np.linspace(0, 1, samples)
        s = radius**2
        _, _, g, gp = self.physical_state(self.values(s), self.parameter)
        hoop = g + 2*s*gp
        query = (1 + s[:, None]) / 2 + (1 - s[:, None]) / 2 * self.end_points
        # Integrate f inward from the zero transverse displacement at the rim.
        w = -(1-s)/4 * (self.values(query)[0] @ self.end_weights)
        u = radius*(hoop-self.poisson*g) * self.thickness**2 / self.radius
        force_scale = self.young * self.thickness**3 / self.radius**2
        return np.column_stack((radius*self.radius, self.direction*w*self.thickness, u,
                                g*force_scale, hoop*force_scale)).tolist()


def solve_curve(radius_mm, h_mm, e_mpa, nu, pressure_mpa, radial_edge, *,
                direction_normal=1, pseudo_time_s=None, initial_nodes=75, tolerance=1e-7, radial_samples=41):
    geometry = np.asarray([radius_mm, h_mm, e_mpa, nu, tolerance], dtype=float)
    if not np.isfinite(geometry).all() or min(radius_mm, h_mm, e_mpa) <= 0 or not -1 < nu < .5:
        raise ValueError("Expected positive radius, thickness and modulus and -1 < nu < 0.5.")
    if radial_edge not in {"released", "fixed"} or direction_normal not in {-1, 1}:
        raise ValueError("radial_edge must be released or fixed and direction_normal must be -1 or 1.")
    if not isinstance(initial_nodes, int) or not 8 <= initial_nodes <= 12000 or not 0 < tolerance < 1:
        raise ValueError("Expected 8 to 12000 initial nodes and a tolerance in (0, 1).")
    if not isinstance(radial_samples, int) or radial_samples < 2:
        raise ValueError("At least two radial field samples are required.")
    pressure = np.asarray(pressure_mpa, dtype=float)
    if (pressure.ndim != 1 or not len(pressure) or not np.isfinite(pressure).all()
            or pressure[0] < 0 or np.any(np.diff(pressure) < 0)):
        raise ValueError("pressure_mpa must contain finite, nonnegative, nondecreasing samples.")
    if pseudo_time_s is not None:
        times = np.asarray(pseudo_time_s, dtype=float)
        if times.shape != pressure.shape or not np.isfinite(times).all() or np.any(np.diff(times) <= 0):
            raise ValueError("pseudo_time_s must be strictly increasing with one value per pressure sample.")
    else:
        times = [None] * len(pressure)

    model = CircularPlate(radius_mm, h_mm, e_mpa, nu, radial_edge, direction_normal, initial_nodes, tolerance)
    parameters = pressure * model.pressure_scale
    if not np.isfinite(parameters).all():
        raise ValueError("The nondimensional pressure exceeds the supported numeric range.")
    history = []
    final_pressure = float(pressure[-1])
    for p, parameter, time in zip(pressure, parameters, times, strict=True):
        model.advance(float(parameter))
        history.append({
            "pseudo_time_s": None if time is None else float(time),
            "pressure_mpa": float(p),
            "fraction_of_final_pressure": float(p)/final_pressure if final_pressure else None,
            "p_R4_over_E_h4": float(parameter),
            **model.summarize(),
        })
    return {
        "schema_version": 1,
        "method": "Axisymmetric Föppl-von Kármán strong form, Kirchhoff-Love bending",
        "solver": f"SciPy {scipy.__version__} solve_bvp",
        "radius_mm": radius_mm,
        "h_mm": h_mm,
        "e_mpa": e_mpa,
        "nu": nu,
        "radial_edge": radial_edge,
        "direction_normal": direction_normal,
        "initial_nodes": initial_nodes,
        "collocation_tolerance": tolerance,
        "linear_center_abs_w_over_h_per_p_R4_over_E_h4": model.linear_compliance,
        "history": history,
        "end_field_columns": ["radius_mm", "transverse_mm", "radial_mm", "N_r_N_per_mm", "N_hoop_N_per_mm"],
        "end_field": model.radial_field(radial_samples),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    request = json.loads(args.request.read_text(encoding="utf-8-sig"))
    result = solve_curve(**request)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
