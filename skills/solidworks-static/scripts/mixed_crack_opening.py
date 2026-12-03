"""Fit signed I/II/III SIFs from paired physical samples behind an interior crack front."""
import argparse
import json
from pathlib import Path

import numpy as np

from crack_opening import fit_apparent, front_frame, unit_vector
from planar_displacement import digest, require


FIELD_KEYS = {
    "paired": ("upper_points_mm", "upper_u_mm", "lower_points_mm", "lower_u_mm"),
    "reflection": ("even_points_mm", "even_u_mm", "odd_points_mm", "odd_u_mm"),
}


def reflected_lips(even, odd, normal):
    """Reconstruct plus/minus displacements for polar-vector fields of known reflection parity."""
    even, odd = np.asarray(even, dtype=float), np.asarray(odd, dtype=float)
    require(even.ndim == 2 and even.shape[1] == 3 and odd.shape == even.shape
            and np.isfinite(even).all() and np.isfinite(odd).all(), "Expected aligned finite even and odd N-by-3 fields")
    normal = unit_vector(normal, "Crack-plane normal")
    difference = even - odd
    return even + odd, difference - 2 * (difference @ normal)[:, None] * normal


def ordered_trace(points, displacement, tip, growth, tolerance):
    points = np.asarray(points, dtype=float)
    displacement = np.asarray(displacement, dtype=float)
    require(points.ndim == 2 and points.shape[1] == 3 and displacement.shape == points.shape
            and len(points) >= 3 and np.isfinite(points).all() and np.isfinite(displacement).all(),
            "Expected at least three finite physical coordinate and displacement triples in mm")
    offset = points - tip
    radius = -(offset @ growth)
    require(np.all(radius >= -tolerance) and np.all(np.linalg.norm(offset + radius[:, None]*growth, axis=1) <= tolerance),
            "Samples must lie on the inward ray from the stated front point")
    order = np.argsort(radius)
    require(np.all(np.diff(radius[order]) > tolerance), "Duplicate or unresolved sample distances")
    return points[order], displacement[order], radius[order], order


def measure(first_points, first_u, second_points, second_u, *, representation, tip_mm, growth, normal,
            young_mpa, poisson, windows_mm, coordinate_tol_mm=1e-6, require_opening=False):
    """Use actual lip samples or upper even/odd samples of the same linear elastic problem."""
    require(representation in FIELD_KEYS, "Choose paired lips or reflection fields")
    require(np.isfinite(young_mpa) and young_mpa > 0 and -1 < poisson < .5, "Invalid isotropic elasticity parameters")
    require(np.isfinite(coordinate_tol_mm) and coordinate_tol_mm > 0, "Expected a positive coordinate tolerance")
    tip = np.asarray(tip_mm, dtype=float)
    require(tip.shape == (3,) and np.isfinite(tip).all(), "Invalid global front point")
    frame = front_frame(growth, normal)
    p1, u1, r1, rows1 = ordered_trace(first_points, first_u, tip, frame[0], coordinate_tol_mm)
    p2, u2, r2, rows2 = ordered_trace(second_points, second_u, tip, frame[0], coordinate_tol_mm)
    require(p1.shape == p2.shape and np.all(np.linalg.norm(p1-p2, axis=1) <= coordinate_tol_mm),
            "The two fields must be sampled at the same undeformed physical positions")
    radius = .5 * (r1 + r2)
    upper, lower = reflected_lips(u1, u2, frame[1]) if representation == "reflection" else (u1, u2)
    jump = (upper - lower) @ frame.T
    opening_factor = young_mpa / (8 * (1 - poisson**2))
    shear_modulus = young_mpa / (2 * (1 + poisson))
    factors = np.array([opening_factor, opening_factor, shear_modulus / 4])
    fits = []
    for inner, outer in windows_mm:
        require(np.isfinite(inner) and np.isfinite(outer) and 0 < inner < outer, "Expected a positive ordered fit range in mm")
        picked = np.flatnonzero((radius > coordinate_tol_mm) & (radius >= inner-coordinate_tol_mm)
                                & (radius <= outer+coordinate_tol_mm))
        require(len(picked) >= 3, "Need three distinct measured radii in each fit window")
        if require_opening:
            require(np.all(jump[picked, 1] > 0), "Nonpositive signed opening with the stated lip order and normal")
        r = radius[picked]
        apparent = jump[picked][:, [1, 0, 2]] * factors * np.sqrt(2*np.pi/r)[:, None]
        intercept, slope, rms = fit_apparent(r, apparent)
        fits.append(dict(window_mm=[inner, outer], indices=picked.tolist(), radii_mm=r.tolist(),
                         apparent_K_MPa_sqrt_mm=apparent.tolist(), signed_K_MPa_sqrt_mm=intercept.tolist(),
                         signed_K_MPa_sqrt_m=(intercept/np.sqrt(1000)).tolist(),
                         slopes_MPa_per_sqrt_mm=slope.tolist(), rms_MPa_sqrt_mm=rms.tolist()))
    require(fits, "Specify a physical fit window")
    return dict(representation=representation, tip_mm=tip.tolist(), e1_growth=frame[0].tolist(),
                e2_normal=frame[1].tolist(), e3_tangent=frame[2].tolist(), E_MPa=young_mpa, nu=poisson,
                coordinate_tol_mm=coordinate_tol_mm, require_opening=require_opening, K_order=["I", "II", "III"],
                first_source_rows=rows1.tolist(), second_source_rows=rows2.tolist(), radius_mm=radius.tolist(),
                upper_u_mm=upper.tolist(), lower_u_mm=lower.tolist(), jump_e1_e2_e3_mm=jump.tolist(), fits=fits)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="NPZ with global mm coordinates and displacements sampled on one inward ray")
    parser.add_argument("output", type=Path)
    parser.add_argument("--representation", choices=FIELD_KEYS, required=True)
    parser.add_argument("--tip-mm", nargs=3, type=float, required=True)
    parser.add_argument("--growth", nargs=3, type=float, required=True)
    parser.add_argument("--normal", nargs=3, type=float, required=True)
    parser.add_argument("--young-mpa", type=float, required=True)
    parser.add_argument("--poisson", type=float, required=True)
    parser.add_argument("--window-mm", nargs=2, type=float, action="append", required=True)
    parser.add_argument("--coordinate-tol-mm", type=float, default=1e-6)
    parser.add_argument("--require-opening", action="store_true", help="Check positive normal opening when required by the load case")
    args = parser.parse_args()
    keys = FIELD_KEYS[args.representation]
    with np.load(args.source, allow_pickle=False) as data:
        result = measure(*(data[key] for key in keys), representation=args.representation, tip_mm=args.tip_mm,
                         growth=args.growth, normal=args.normal, young_mpa=args.young_mpa, poisson=args.poisson,
                         windows_mm=args.window_mm, coordinate_tol_mm=args.coordinate_tol_mm,
                         require_opening=args.require_opening)
    result["source"] = dict(path=args.source.resolve().as_posix(), sha256=digest(args.source), keys=list(keys))
    with args.output.open("x", encoding="utf8") as stream:
        stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
