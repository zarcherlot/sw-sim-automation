"""Consistent Newton solve for diffuse surface-to-ambient radiation at quadrature points."""
from dataclasses import dataclass
import math

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.linalg import spsolve


@dataclass(frozen=True)
class AmbientQuadrature:
    basis: csr_matrix
    area_weights_m2: np.ndarray
    coefficients: np.ndarray
    ambient: np.ndarray
    groups: dict[str, slice]


def solve_radiation(matrix, forcing, theta, fixed, free, kelvin_offset, quadrature):
    basis = quadrature.basis
    free_basis = basis[:, free]
    free_conduction = matrix[free][:, free]
    ambient = quadrature.ambient

    def valid(values, surface_K):
        kelvin = values + kelvin_offset
        return np.isfinite(kelvin).all() and np.isfinite(surface_K).all() and np.all(kelvin >= 0) and np.all(surface_K >= 0)

    def residual(values, surface_K):
        # Factoring T^4 - Ta^4 reduces cancellation close to ambient.
        powers = quadrature.coefficients * (surface_K - ambient) * (surface_K + ambient) * (surface_K**2 + ambient**2)
        conducted = matrix @ values
        radiant = basis.T @ powers
        total = conducted + radiant - forcing
        scale = max(np.linalg.norm(term, np.inf) for term in (conducted, radiant, forcing))
        limit = 1e-12 + 1e-11 * scale
        return total, powers, float(abs(total[free]).max(initial=0)), float(limit)

    surface_K = basis @ theta + kelvin_offset
    if not valid(theta, surface_K):
        theta[free] = theta[fixed].mean() if fixed.size else 0.0
        surface_K = basis @ theta + kelvin_offset
    if not valid(theta, surface_K):
        raise ValueError("The initial radiation field must have nonnegative absolute temperature.")
    for iteration in range(31):
        total, powers, error, limit = residual(theta, surface_K)
        if not np.isfinite(total).all() or not math.isfinite(limit):
            raise ValueError("Radiation produced nonfinite powers.")
        if error <= limit:
            return theta, total, powers, surface_K, {"iterations": iteration, "free_node_residual_limit_W": limit}
        tangent = free_basis.T @ free_basis.multiply((4 * quadrature.coefficients * surface_K**3)[:, None])
        update = spsolve((free_conduction + tangent).tocsc(), -total[free])
        for backtrack in range(20):
            candidate = theta.copy()
            candidate[free] += (0.5**backtrack) * update
            candidate_K = basis @ candidate + kelvin_offset
            if valid(candidate, candidate_K) and residual(candidate, candidate_K)[2] < error:
                theta, surface_K = candidate, candidate_K
                break
        else:
            raise ValueError("Ambient radiation Newton step could not decrease the free-node residual.")
    raise ValueError("Ambient radiation Newton solve did not converge.")
