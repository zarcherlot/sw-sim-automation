"""Recover mode I from a straight quadratic edge trace on a symmetry-modelled upper crack face."""
import argparse
import json
from pathlib import Path

import numpy as np

from planar_displacement import digest, require


def point_rows(triangles, ids, node_count):
    triangles = np.asarray(triangles)
    require(triangles.dtype.kind in "iu" and triangles.ndim == 2 and
            triangles.shape[1] == 6 and len(triangles) > 0, "Expected integer Tri6 face connectivity")
    if ids is not None:
        ids = np.asarray(ids)
        require(ids.dtype.kind in "iu" and ids.shape == (node_count,) and
                len(np.unique(ids)) == node_count, "Expected one unique integer node ID per field row")
        order = np.argsort(ids)
        index = np.searchsorted(ids[order], triangles)
        require(np.all(index < node_count) and np.array_equal(ids[order[index]], triangles),
                "Unknown node ID on crack face")
        triangles = order[index]
    require(triangles.min() >= 0 and triangles.max() < node_count, "Crack-face row index outside field")
    require(np.all(np.diff(np.sort(triangles, axis=1), axis=1) > 0), "Repeated node in a crack-face triangle")
    return triangles


def unit_vector(vector, name):
    vector = np.asarray(vector, dtype=float)
    require(vector.shape == (3,) and np.isclose(np.linalg.norm(vector), 1, rtol=0, atol=1e-8),
            f"{name} must be a finite unit vector")
    return vector / np.linalg.norm(vector)


def front_frame(growth, normal):
    """Rows are the growth direction, the lower-to-upper normal and their right-handed tangent."""
    growth = unit_vector(growth, "Outward growth direction")
    normal = unit_vector(normal, "Upper-face opening direction")
    require(abs(growth @ normal) < 1e-8, "Growth and opening directions must be orthogonal")
    return np.stack((growth, normal, np.cross(growth, normal)))


def fit_apparent(radius, apparent):
    """Unweighted intercept and slope in physical length units, for one or several SIFs."""
    design = np.column_stack((np.ones(len(radius)), radius))
    coeff, _, rank, _ = np.linalg.lstsq(design, apparent, rcond=None)
    require(rank == 2 and np.isfinite(coeff).all(), "Unresolved crack-front intercept")
    rms = np.sqrt(np.mean((apparent - design @ coeff) ** 2, axis=0))
    return coeff[0], coeff[1], rms


def quadratic_trace(points, triangles, tip, growth, tol):
    # Keep edge membership from Tri6 connectivity; a node on the line alone cannot define an edge.
    offset = points - tip
    radii = -(offset @ growth)
    on_ray = (radii >= -tol) & (np.linalg.norm(offset + radii[:, None] * growth, axis=1) <= tol)
    edges = triangles[:, ((0, 3, 1), (1, 4, 2), (2, 5, 0))].reshape(-1, 3)
    edges = edges[on_ray[edges[:, 0]] & on_ray[edges[:, 2]]]
    require(len(edges) > 0, "No quadratic crack-face edge on the inward ray")
    require(np.all(on_ray[edges[:, 1]]), "A crack-face edge curves away from the straight sampling ray")
    reverse = radii[edges[:, 0]] > radii[edges[:, 2]]
    edges[reverse] = edges[reverse, ::-1]
    edges = np.unique(edges, axis=0)
    edges = edges[np.argsort(radii[edges[:, 0]])]
    r = radii[edges]
    require(np.linalg.norm(offset[edges[0, 0]]) <= tol, "Sampling chain does not start at the crack tip")
    require(np.array_equal(edges[:-1, 2], edges[1:, 0]), "Disconnected, overlapping or branched crack-face edge chain")
    require(len(np.unique(edges[:, 1])) == len(edges) and
            not np.intersect1d(edges[:, 1], edges[:, (0, 2)]).size, "Inconsistent midside node topology")
    length = r[:, 2] - r[:, 0]
    require(np.all(length > 2*tol), "Trace edge too short for the coordinate tolerance")
    frac = (r[:, 1] - r[:, 0]) / length
    # dr/dt at t=0 and 1 is h*(4*f-1) and h*(3-4*f). A tip quarter point has dr/dt=0 at t=0.
    eps = 64 * np.finfo(float).eps * np.maximum(1., np.abs(points[edges]).max(axis=(1, 2))) / length
    require(np.all(frac >= .25-eps) and np.all(frac <= .75+eps), "Nonmonotone quadratic edge map")
    require(np.all(frac[1:] > .25+eps[1:]) and np.all(frac < .75-eps),
            "Singular radial map away from the selected crack tip")
    return edges, r, frac


def lip_samples(r, normal_displacement, sample):
    require(sample[0] >= r[0, 0] and sample[-1] <= r[-1, 2], "Requested range extends beyond the crack-face chain")
    idx = np.searchsorted(r[:, 2], sample, side="left")
    near, mid, far = r[idx].T
    length, to_mid = far - near, mid - near
    # Invert r(t) in physical mm, including the zero derivative at a quarter-point tip.
    low, high = np.zeros(len(sample)), np.ones(len(sample))
    for _ in range(52):
        t = (low + high) / 2
        physical = near + t*((4*to_mid-length) + 2*t*(length-2*to_mid))
        low = np.where(physical < sample, t, low)
        high = np.where(physical < sample, high, t)
    t = (low + high) / 2
    shape = np.column_stack(((1-t)*(1-2*t), 4*t*(1-t), t*(2*t-1)))
    return np.sum(shape * normal_displacement[idx], axis=1), idx


def measure(points, displacement, triangles, *, tip_mm, growth, normal, young_mpa, poisson,
            windows_mm, samples, coordinate_tol_mm, tip_u_tol_mm, tip_fraction=None, node_ids=None):
    """Assumes homogeneous isotropic elasticity, local plane strain and established mode-I mirror symmetry."""
    points = np.asarray(points, dtype=float)
    displacement = np.asarray(displacement, dtype=float)
    require(points.ndim == 2 and points.shape[1] == 3 and displacement.shape == points.shape and
            np.isfinite(points).all() and np.isfinite(displacement).all(), "Expected finite N-by-3 coordinates and displacements in mm")
    require(np.isfinite(young_mpa) and young_mpa > 0 and -1 < poisson < .5, "Invalid isotropic elasticity parameters")
    require(np.isfinite(coordinate_tol_mm) and coordinate_tol_mm > 0 and
            np.isfinite(tip_u_tol_mm) and tip_u_tol_mm >= 0, "Invalid coordinate or tip displacement tolerance")
    require(isinstance(samples, int) and samples >= 3, "Use at least three physical sample radii per fit")
    tip = np.asarray(tip_mm, dtype=float)
    require(tip.shape == (3,) and np.isfinite(tip).all(), "Invalid global tip coordinates")
    growth, normal, tangent = front_frame(growth, normal)
    triangles = point_rows(triangles, node_ids, len(points))
    edges, radii, fractions = quadratic_trace(points, triangles, tip, growth, coordinate_tol_mm)
    if tip_fraction is not None:
        first_length = radii[0, 2] - radii[0, 0]
        require(tip_fraction in (.25, .5) and abs(fractions[0]-tip_fraction)*first_length <= coordinate_tol_mm,
                "Tip-edge midside node does not match the declared fraction from the front")
    normal_u = displacement[edges] @ normal
    require(abs(normal_u[0, 0]) <= tip_u_tol_mm, "Upper-face tip has nonzero normal displacement in this symmetry frame")
    eprime = young_mpa / (1-poisson**2)
    fits = []
    for inner, outer in windows_mm:
        require(np.isfinite(inner) and np.isfinite(outer) and 0 < inner < outer, "Expected a positive ordered fit range in mm")
        sample = np.linspace(inner, outer, samples)
        upper, idx = lip_samples(radii, normal_u, sample)
        opening = 2*upper
        require(np.all(opening > 0), "Nonpositive signed opening on the stated upper face")
        apparent = eprime * opening * np.sqrt(2*np.pi/sample) / 8
        ki, slope, rms = fit_apparent(sample, apparent)
        require(ki > 0, "Unresolved positive mode-I intercept")
        fits.append(dict(range_mm=[inner, outer], K_I_MPa_sqrt_mm=ki, slope_MPa_per_sqrt_mm=slope,
                         rms_MPa_sqrt_mm=float(rms), sampled_edges=int(len(np.unique(idx))),
                         sample_r_mm=sample.tolist(), upper_normal_mm=upper.tolist(), opening_jump_mm=opening.tolist(),
                         apparent_K_MPa_sqrt_mm=apparent.tolist()))
    require(fits, "Specify a physical sampling range")
    values = [f["K_I_MPa_sqrt_mm"] for f in fits]
    return dict(method="Mode-I displacement correlation, symmetric upper crack face", unit="MPa*mm^0.5",
                tip_mm=tip.tolist(), e1_growth=growth.tolist(), e2_opening=normal.tolist(),
                e3_tangent=tangent.tolist(), E_MPa=young_mpa, nu=poisson, Eprime_MPa=eprime,
                coordinate_tolerance_mm=coordinate_tol_mm, tip_normal_u_tolerance_mm=tip_u_tol_mm,
                tip_normal_u_mm=float(normal_u[0, 0]), trace_edges=len(edges),
                measured_tip_midside_fraction=float(fractions[0]), tip_edge_length_mm=float(radii[0, 2]-radii[0, 0]),
                trace_extent_mm=float(radii[-1, 2]), fits=fits, first_window_K_I_MPa_sqrt_mm=values[0],
                window_range_over_first=(max(values)-min(values))/values[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("field", type=Path, help="NPZ containing undeformed coordinates [mm], upper-face displacement [mm], Tri6 connectivity")
    parser.add_argument("output", type=Path)
    parser.add_argument("--points-key", default="points")
    parser.add_argument("--u-key", default="displacement")
    parser.add_argument("--tri-key", default="crack_tri6")
    parser.add_argument("--ids-key", help="Array of node IDs if Tri6 uses IDs instead of zero-based field rows")
    parser.add_argument("--tip-mm", nargs=3, type=float, required=True)
    parser.add_argument("--growth", nargs=3, type=float, required=True)
    parser.add_argument("--normal", nargs=3, type=float, required=True)
    parser.add_argument("--young-mpa", type=float, required=True)
    parser.add_argument("--poisson", type=float, required=True)
    parser.add_argument("--window-mm", nargs=2, type=float, action="append", required=True)
    parser.add_argument("--samples", type=int, required=True)
    parser.add_argument("--coordinate-tol-mm", type=float, default=1e-6)
    parser.add_argument("--tip-u-tol-mm", type=float, default=1e-10)
    parser.add_argument("--tip-fraction", type=float, choices=(.25, .5), help="Check the intended first-edge geometry")
    args = parser.parse_args()
    with np.load(args.field, allow_pickle=False) as data:
        result = measure(data[args.points_key], data[args.u_key], data[args.tri_key],
                         tip_mm=args.tip_mm, growth=args.growth, normal=args.normal, young_mpa=args.young_mpa,
                         poisson=args.poisson, windows_mm=args.window_mm, samples=args.samples,
                         coordinate_tol_mm=args.coordinate_tol_mm, tip_u_tol_mm=args.tip_u_tol_mm,
                         tip_fraction=args.tip_fraction, node_ids=data[args.ids_key] if args.ids_key else None)
    result["source"] = dict(path=args.field.resolve().as_posix(), sha256=digest(args.field),
                            points_key=args.points_key, displacement_key=args.u_key, tri6_key=args.tri_key,
                            connectivity_id_key=args.ids_key)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
