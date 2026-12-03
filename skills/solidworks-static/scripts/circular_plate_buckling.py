"""First elastic buckling branches of a uniform, full circular Kirchhoff plate."""
import argparse
import json
import math
from pathlib import Path

from scipy.optimize import brentq
from scipy.special import jn_zeros, jv


def simply_supported_root(order, poisson):
    # w = a*r**m + b*J_m(x*r/R).  With w(R)=M_r(R)=0, the determinant is
    # x*J_m - (1-nu)*J_(m+1).  The recurrence below avoids cancellation for
    # m=0, nu close to -1. J_(m+1) is nonzero before the first zero of J_m.
    def residual(x):
        if x == 0:
            return 2 * order + 1 + poisson
        return 2 * order + 1 + poisson - x * jv(order + 2, x) / jv(order + 1, x)

    # Starting at m avoids underflow of high-order Bessel functions near zero.
    lower = float(order)
    upper = float(jn_zeros(order, 1)[0])
    if not math.isfinite(upper) or not residual(lower) > 0 or not residual(upper) < 0:
        raise ValueError(f"Could not bracket the first positive root for order {order}.")
    return brentq(residual, lower, upper, xtol=1e-14)


def spectrum(radius_mm, thickness_mm, young_mpa, poisson, max_order, edge_load_n_per_mm=1.0):
    """Positive loads denote inward compression. Inputs use mm, N and MPa."""
    positive = (radius_mm, thickness_mm, young_mpa, edge_load_n_per_mm)
    if not all(math.isfinite(v) and v > 0 for v in positive):
        raise ValueError("Radius, thickness, Young's modulus and reference edge load must be finite and positive.")
    if not -1 < poisson < .5:
        raise ValueError("The Poisson ratio must be between -1 and 0.5.")
    if type(max_order) is not int or max_order < 0:
        raise ValueError("The maximum circumferential order must be a nonnegative integer.")
    rigidity = young_mpa * thickness_mm**3 / (12 * (1 - poisson**2))
    branches = {"clamped": [], "simply_supported": []}
    for order in range(max_order + 1):
        roots = {"clamped": float(jn_zeros(order + 1, 1)[0]),
                 "simply_supported": simply_supported_root(order, poisson)}
        for support, root in roots.items():
            critical = rigidity * (root / radius_mm)**2
            if not math.isfinite(critical) or critical <= 0:
                raise ValueError(f"Unresolved critical load for {support}, order {order}.")
            branches[support].append({"order": order, "root": root, "edge_load_N_per_mm": critical,
                                      "load_factor": critical / edge_load_n_per_mm})
    return {
        "model": "linear isotropic Kirchhoff plate, full disk under uniform radial edge compression",
        "radius_mm": radius_mm, "thickness_mm": thickness_mm, "young_MPa": young_mpa, "poisson": poisson,
        "bending_rigidity_N_mm": rigidity, "max_circumferential_order": max_order,
        "reference": {"edge_load_N_per_mm": edge_load_n_per_mm,
                      "outer_face_pressure_MPa": edge_load_n_per_mm / thickness_mm,
                      "integrated_radial_load_magnitude_N": 2 * math.pi * radius_mm * edge_load_n_per_mm,
                      "resultant_xyz_N": [0., 0., 0.]},
        "first_positive_by_order": branches,
        "minimum_among_examined": {support: min(rows, key=lambda t: t["edge_load_N_per_mm"])
                                   for support, rows in branches.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--radius-mm", type=float, required=True)
    parser.add_argument("--thickness-mm", type=float, required=True)
    parser.add_argument("--young-mpa", type=float, required=True)
    parser.add_argument("--poisson", type=float, required=True)
    parser.add_argument("--max-order", type=int, required=True)
    parser.add_argument("--edge-load-n-per-mm", type=float, default=1.)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = spectrum(args.radius_mm, args.thickness_mm, args.young_mpa, args.poisson,
                          args.max_order, args.edge_load_n_per_mm)
        encoded = json.dumps(result, indent=2, allow_nan=False) + "\n"
        with args.output.open("x", encoding="utf-8") as handle:
            handle.write(encoded)
    except (ValueError, OverflowError, OSError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
