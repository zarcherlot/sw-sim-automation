"""Center response of a simply supported or clamped plate under uniform dead pressure.

Uses a symmetric quarter plate, Foppl-von Karman membrane strains, and
Kirchhoff-Love bending. Mechanical inputs are mm and MPa. The in-plane
support can be fixed, normal-only fixed, free on a straight edge, or
fully released. See references/nonlinear-flat-plate.md.
"""

import argparse
import json
from pathlib import Path

import numpy as np
import scipy
from numpy.polynomial.legendre import legder, leggauss, legval
from scipy.linalg import cho_factor, cho_solve, cholesky, solve


INPLANE_BOUNDARIES = ("locked", "normal_fixed", "straight_free", "released")
TRANSVERSE_BOUNDARIES = ("simply_supported", "clamped")


def tensor(a, b):
    return (a[:, :, None] * b[:, None, :]).reshape(len(a), -1)


def legendre_basis(x, n, parity, vanishes_at_one):
    indices = 2 * np.arange(n) + parity
    basis = np.eye(indices[-1] + 3)
    coefficients = basis[:, indices]
    if vanishes_at_one:
        coefficients = coefficients - basis[:, indices + 2]
    return legval(x, coefficients).T, legval(x, legder(coefficients)).T


def clamped_axis_basis(x, modes):
    """Even polynomials with double zeros at the two clamped outer edges."""
    coefficients = np.eye(2 * modes - 1)[:, ::2]
    values, derivative, second = (
        legval(x, legder(coefficients, m=order)).T for order in range(3)
    )
    x = x[:, None]
    factor = (1 - x**2)**2
    factor_derivative = -4 * x * (1 - x**2)
    factor_second = -4 + 12 * x**2
    return (factor * values,
            factor * derivative + factor_derivative * values,
            factor * second + 2 * factor_derivative * derivative + factor_second * values)


def navier_compliance(aspect_x_over_y, terms=120):
    """Exact series for (w_center / h) / (p L_x^4 / (D h)) in linear bending."""
    wave = (np.arange(terms) + 0.5) * np.pi
    integral = np.sin(wave) / wave
    eigenvalues = wave[:, None]**2 + (aspect_x_over_y * wave[None, :])**2
    return float(np.sum(4 * np.outer(integral, integral) / eigenvalues**2))


class RectangularPlate:
    def __init__(self, modes, quadrature, nu, aspect, inplane_boundary, transverse_boundary="simply_supported",
                 *, circumferential_strain_coefficient=0.0):
        self.modes = modes
        self.aspect = aspect
        self.boundary = inplane_boundary
        self.transverse_boundary = transverse_boundary
        self.circumferential_strain_coefficient = circumferential_strain_coefficient
        self.wave = (np.arange(modes) + 0.5) * np.pi
        self.constitutive = np.array([[1, nu, 0], [nu, 1, 0], [0, 0, (1 - nu) / 2]])
        self.transform = cholesky(self.constitutive)
        points, weights = leggauss(quadrature)
        points, weights = (points + 1) / 2, weights / 2
        x, y = (axis.ravel() for axis in np.meshgrid(points, points, indexing="ij"))
        self.weights = np.outer(weights, weights).ravel()
        self.sqrt_membrane_weights = np.sqrt(12 * self.weights)
        if transverse_boundary == "clamped":
            displacement, self.wx, self.wy, curvature = self.clamped_transverse_basis(x, y)
            weighted = np.sqrt(self.weights)[:, None, None] * (self.transform @ curvature)
            bending_design = weighted.reshape(-1, modes**2)
            self.bending_stiffness = bending_design.T @ bending_design
        else:
            displacement, self.wx, self.wy = self.transverse_basis(x, y)
            eigenvalues = self.wave[:, None]**2 + (aspect * self.wave[None, :])**2
            self.bending_stiffness = np.diag(eigenvalues.ravel()**2)
        self.circumferential_strain = circumferential_strain_coefficient * displacement
        self.pressure_load = self.weights @ displacement
        origin = np.zeros(1)
        self.center = self.transverse_basis(origin, origin)[0][0]
        _, _, design = self.membrane_basis(x, y)
        self.inplane_matrix = self.weight_strain(design)
        self.inplane_factor = cho_factor(self.inplane_matrix.T @ self.inplane_matrix)

    def transverse_basis(self, x, y):
        if self.transverse_boundary == "clamped":
            return self.clamped_transverse_basis(x, y)[:3]
        wave = self.wave
        cos_x, cos_y = (np.sqrt(2) * np.cos(t[:, None] * wave) for t in (x, y))
        dx, dy = (-np.sqrt(2) * np.sin(t[:, None] * wave) * wave for t in (x, y))
        return tensor(cos_x, cos_y), tensor(dx, cos_y), self.aspect * tensor(cos_x, dy)

    def clamped_transverse_basis(self, x, y):
        value_x, dx, dxx = clamped_axis_basis(x, self.modes)
        value_y, dy, dyy = clamped_axis_basis(y, self.modes)
        curvature = np.stack((tensor(dxx, value_y),
                              self.aspect**2 * tensor(value_x, dyy),
                              2 * self.aspect * tensor(dx, dy)), axis=1)
        return tensor(value_x, value_y), tensor(dx, value_y), self.aspect * tensor(value_x, dy), curvature

    def membrane_basis(self, x, y):
        normal_zero = self.boundary != "released"
        tangent_zero = self.boundary == "locked"
        odd_x, odd_x_prime = legendre_basis(x, self.modes, 1, normal_zero)
        odd_y, odd_y_prime = legendre_basis(y, self.modes, 1, normal_zero)
        even_x, even_x_prime = legendre_basis(x, self.modes, 0, tangent_zero)
        even_y, even_y_prime = legendre_basis(y, self.modes, 0, tangent_zero)
        u = tensor(odd_x, even_y)
        v = tensor(even_x, odd_y)
        ux, uy = tensor(odd_x_prime, even_y), self.aspect * tensor(odd_x, even_y_prime)
        vx, vy = tensor(even_x_prime, odd_y), self.aspect * tensor(even_x, odd_y_prime)
        if self.boundary == "straight_free":
            # Add one constant normal displacement per physical edge. Varying
            # it balances the normal resultant, while the edge stays straight.
            u, v = np.column_stack((u, x)), np.column_stack((v, y))
            ux, vy = np.column_stack((ux, np.ones_like(x))), np.column_stack((vy, self.aspect * np.ones_like(y)))
            uy, vx = np.column_stack((uy, np.zeros_like(x))), np.column_stack((vx, np.zeros_like(y)))
        n = u.shape[1]
        derivatives = np.zeros((len(x), 3, 2 * n))
        derivatives[:, 0, :n] = ux
        derivatives[:, 1, n:] = vy
        derivatives[:, 2, :n] = uy
        derivatives[:, 2, n:] = vx
        return u, v, derivatives

    def weight_strain(self, derivative):
        weighted = self.sqrt_membrane_weights[:, None, None] * (self.transform @ derivative)
        return np.ascontiguousarray(weighted.reshape(-1, derivative.shape[-1]))

    def state(self, w, qbar, *, tangent=False):
        dx, dy = self.wx @ w, self.wy @ w
        nonlinear_strain = np.column_stack((self.circumferential_strain @ w + dx**2 / 2, dy**2 / 2, dx * dy))
        weighted = (self.sqrt_membrane_weights[:, None] * (nonlinear_strain @ self.transform.T)).ravel()
        u = -cho_solve(self.inplane_factor, self.inplane_matrix.T @ weighted)
        membrane = weighted + self.inplane_matrix @ u
        bending_force = self.bending_stiffness @ w
        bending_energy = 0.5 * np.dot(bending_force, w)
        membrane_energy = 0.5 * np.dot(membrane, membrane)
        pressure_potential = qbar * np.dot(self.pressure_load, w)
        nx, ny, nxy = (self.sqrt_membrane_weights[:, None] * (membrane.reshape(-1, 3) @ self.transform)).T
        g = bending_force - qbar * self.pressure_load + self.circumferential_strain.T @ nx
        g += self.wx.T @ (nx * dx + nxy * dy) + self.wy.T @ (ny * dy + nxy * dx)
        energies = np.array([bending_energy, membrane_energy, pressure_potential])
        if not tangent:
            return g, energies, u
        slope_variation = np.stack((
            self.circumferential_strain + dx[:, None] * self.wx,
            dy[:, None] * self.wy,
            dy[:, None] * self.wx + dx[:, None] * self.wy,
        ), axis=1)
        deriv = self.weight_strain(slope_variation)
        cross = self.inplane_matrix.T @ deriv
        k = self.bending_stiffness + deriv.T @ deriv - cross.T @ cho_solve(self.inplane_factor, cross)
        k += self.wx.T @ (nx[:, None] * self.wx + nxy[:, None] * self.wy)
        k += self.wy.T @ (ny[:, None] * self.wy + nxy[:, None] * self.wx)
        return g, energies, u, k

    def equilibrium(self, initial, qbar):
        w = initial.copy()
        force_norm = np.linalg.norm(qbar * self.pressure_load)
        for iteration in range(31):
            residual, terms, u, tangent = self.state(w, qbar, tangent=True)
            relative_residual = np.linalg.norm(residual) / force_norm
            if relative_residual < 4e-11:
                return w, u, iteration, float(relative_residual), terms
            direction = solve(tangent, -residual, assume_a="sym")
            old_potential = terms[0] + terms[1] - terms[2]
            tolerance = 2e-14 * max(1.0, abs(old_potential))
            for exponent in range(16):
                candidate = w + 0.5**exponent * direction
                new_residual, (bend, membrane, pressure), _ = self.state(candidate, qbar)
                if bend + membrane - pressure <= old_potential + tolerance or np.linalg.norm(new_residual) < 0.5 * np.linalg.norm(residual):
                    w = candidate
                    break
            else:
                raise ArithmeticError(f"Line search failed at p L_x^4/(D h)={qbar:.9g}")
        raise ArithmeticError(f"Newton iteration did not converge at p L_x^4/(D h)={qbar:.9g}")

    def edge_fields(self, w, u, thickness, half_x, half_y, young, nu):
        points, weights = leggauss(max(32, 4 * self.modes + 8))
        points, weights = (points + 1) / 2, weights / 2
        positions = np.r_[points, 0.5]
        ones = np.ones_like(positions)
        stress_scale = young * thickness / (1 - nu**2) * (thickness / half_x)**2
        u_values, v_values = np.split(u, 2)
        out = {}
        for name, x, y, length, normal_component in (
            ("right_x_positive", ones, positions, half_y, 0),
            ("upper_y_positive", positions, ones, half_x, 1),
        ):
            transverse, gx, gy = self.transverse_basis(x, y)
            ux, uy, design = self.membrane_basis(x, y)
            dx, dy = gx @ w, gy @ w
            strain = design @ u + np.column_stack((dx**2 / 2, dy**2 / 2, dx * dy))
            strain[:, 0] += self.circumferential_strain_coefficient * (transverse @ w)
            traction = stress_scale * (strain @ self.constitutive)
            normal_and_shear = traction[:-1, [normal_component, 2]]
            translation = np.column_stack((ux @ u_values, uy @ v_values)) * thickness**2 / half_x
            out[name] = {
                "edge_midpoint_inplane_mm": translation[-1, :].tolist(),
                "normal_inplane_displacement_span_mm": float(np.ptp(translation[:, normal_component])),
                "max_abs_transverse_over_h": float(np.max(abs(transverse @ w))),
                "normal_and_tangent_membrane_resultant_N": (length * (weights @ normal_and_shear)).tolist(),
                "normal_and_tangent_membrane_traction_rms_N_per_mm": np.sqrt(weights @ normal_and_shear**2).tolist(),
            }
            if self.transverse_boundary == "clamped":
                slope = (dx, dy)[normal_component] * thickness / half_x
                out[name]["max_abs_transverse_normal_slope"] = float(np.max(abs(slope)))
                out[name]["max_abs_inplane_displacement_mm"] = np.max(abs(translation), axis=0).tolist()
        return out


def solve_curve(a_mm, b_mm, h_mm, e_mpa, nu, pressure_mpa, inplane_boundary,
                modes=10, quadrature=None, direction_z=1, transverse_boundary="simply_supported", time_s=None):
    """Solve at absolute pressure magnitudes with optional paired static load times."""
    properties = np.asarray([a_mm, b_mm, h_mm, e_mpa, nu], dtype=float)
    if not np.all(np.isfinite(properties)) or np.any(properties[:4] <= 0) or not -1 < nu < 0.5:
        raise ValueError("Positive finite dimensions and E and -1 < nu < 0.5 are required")
    if inplane_boundary not in INPLANE_BOUNDARIES or direction_z not in (-1, 1):
        raise ValueError("An available in-plane condition and direction_z of +1 or -1 are required")
    if transverse_boundary not in TRANSVERSE_BOUNDARIES:
        raise ValueError("transverse_boundary must be simply_supported or clamped")
    if type(modes) is not int or modes < 1:
        raise ValueError("modes must be a positive integer")
    if quadrature is None:
        quadrature = max(32, 4 * modes + 8)
    if type(quadrature) is not int or quadrature < 2 * modes + 3:
        raise ValueError("Quadrature underintegrates the in-plane polynomial basis")
    if transverse_boundary == "clamped" and quadrature < 4 * modes + 5:
        raise ValueError("Clamped quartic membrane energy requires at least 4*modes+5 Gauss points per axis")
    pressures = np.asarray(pressure_mpa, dtype=float)
    if (pressures.ndim != 1 or not len(pressures) or not np.all(np.isfinite(pressures))
            or pressures[0] < 0 or np.any(np.diff(pressures) <= 0)):
        raise ValueError("pressure_mpa requires finite, strictly increasing nonnegative magnitudes")
    times = None
    if time_s is not None:
        times = np.asarray(time_s, dtype=float)
        if (times.shape != pressures.shape or not np.all(np.isfinite(times))
                or np.any(np.diff(times) <= 0) or pressures[0] != 0):
            raise ValueError("time_s requires one finite increasing time per pressure and an unloaded first sample")
    elif pressures[0] != 0:
        pressures = np.r_[0, pressures]
    half_x, half_y = a_mm / 2, b_mm / 2
    ratio = half_x / half_y
    d = e_mpa * h_mm**3 / (12 * (1 - nu**2))
    energy_unit = d * h_mm**2 * half_y / half_x**3
    plate = RectangularPlate(modes, quadrature, nu, ratio, inplane_boundary, transverse_boundary)
    linear = float(plate.center @ solve(plate.bending_stiffness, plate.pressure_load, assume_a="pos"))
    navier = navier_compliance(ratio) if transverse_boundary == "simply_supported" else None
    w = np.zeros(modes**2)
    u = np.zeros(plate.inplane_matrix.shape[1])
    previous_load = previous_mean = integrated_work = 0.0
    curve = []
    for index, magnitude in enumerate(pressures):
        qbar = float(magnitude * half_x**4 / (d * h_mm))
        if qbar:
            w, u, iterations, residual, (bending, membrane, potential) = plate.equilibrium(w, qbar)
        else:
            iterations = residual = bending = membrane = potential = 0
        mean = float(plate.pressure_load @ w)
        integrated_work += (qbar + previous_load) / 2 * (mean - previous_mean)
        previous_load, previous_mean = qbar, mean
        center = float(plate.center @ w)
        strain_energy = bending + membrane
        row = {
            "pressure_magnitude_mpa": float(magnitude), "pressure_global_z_mpa": float(direction_z * magnitude),
            "p_a4_over_E_h4": float(magnitude * a_mm**4 / (e_mpa * h_mm**4)), "p_Lx4_over_D_h": qbar,
            "w_center_over_h": direction_z * center, "abs_w_center_over_h": abs(center),
            "w_center_mm": direction_z * center * h_mm, "mean_w_over_h": direction_z * mean,
            "bending_energy_Nmm": float(bending * energy_unit), "membrane_energy_Nmm": float(membrane * energy_unit),
            "increment_integrated_work_Nmm": integrated_work * energy_unit,
            "relative_work_integration_gap": float(abs(integrated_work - strain_energy) / strain_energy) if strain_energy else 0.0,
            "relative_equilibrium_residual": residual, "newton_iterations": iterations,
            "relative_energy_identity_residual": float(abs(potential - 2*bending - 4*membrane) / abs(potential)) if potential else 0.0,
        }
        if times is not None:
            row["time_s"] = float(times[index])
        curve.append(row)
    return {
        "model": {"a_mm": a_mm, "b_mm": b_mm, "h_mm": h_mm, "e_mpa": e_mpa, "nu": nu,
                  "quarter_half_sizes_mm": [half_x, half_y], "inplane_boundary": inplane_boundary,
                  "transverse_boundary": transverse_boundary,
                  "direction_z": direction_z, "bending_rigidity_Nmm": d, "modes_per_axis": modes,
                  "gauss_points_per_axis": quadrature},
        "linear_check": {"ritz_compliance": linear, "navier_compliance": navier,
                         "relative_difference": abs(linear / navier - 1) if navier is not None else None},
        "history": curve, "last_load_physical_edges": plate.edge_fields(w, u, h_mm, half_x, half_y, e_mpa, nu),
        "numpy_version": np.__version__, "scipy_version": scipy.__version__,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_json", type=Path)
    parser.add_argument("output_json", type=Path)
    args = parser.parse_args()
    inputs = json.loads(args.input_json.read_text(encoding="utf-8-sig"))
    result = solve_curve(**inputs)
    with args.output_json.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
