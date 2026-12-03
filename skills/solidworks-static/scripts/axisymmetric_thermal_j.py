"""Signed thermoelastic domain J of a circular crack in a mirrored axisymmetric Quad9 field."""
import argparse
import json
from pathlib import Path

import numpy as np
from skfem import ElementQuad2
from skfem.quadrature import get_quadrature
from skfem.refdom import RefQuad

from planar_displacement import digest, require

TERM_NAMES = ("radial_mechanical", "shear_mechanical", "hoop_mechanical",
              "eigenstrain_energy", "spatial_temperature_gradient")


def domain_densities(grad_u, delta_t, dtemp_dr, radius, q, qr, qz, young, poisson, alpha):
    """One signed density per point and crown. Tensor axes are (r,z,theta)."""
    strain = .5 * (grad_u + grad_u.swapaxes(1, 2))
    elastic = strain - (alpha * delta_t)[:, None, None] * np.eye(3)
    mu = young / (2 * (1 + poisson))
    lam = 2 * mu * poisson / (1 - 2 * poisson)
    stress = 2 * mu * elastic + (lam * elastic.trace(axis1=1, axis2=2))[:, None, None] * np.eye(3)
    total_work = .5 * np.einsum("eij,eij->e", stress, strain)
    stress_trace = stress.trace(axis1=1, axis2=2)
    transport = np.einsum("eji,ei->ej", stress, grad_u[:, :, 0])
    hoop_q = q / radius[:, None]
    return (
        (transport[:, 0] - total_work)[:, None] * qr,
        transport[:, 1, None] * qz,
        (stress[:, 2, 2] * grad_u[:, 2, 2] - total_work)[:, None] * hoop_q,
        (.5 * alpha * delta_t * stress_trace)[:, None] * (qr + hoop_q),
        (alpha * stress_trace * dtemp_dr)[:, None] * q,
    )


def field_rows(ids, connectivity):
    require(ids.ndim == 1 and ids.size > 0 and ids.dtype.kind in "iu" and len(np.unique(ids)) == len(ids),
            "Expected a unique integer node ID per field row")
    require(connectivity.ndim == 2 and connectivity.shape[1] == 9 and len(connectivity) > 0
            and connectivity.dtype.kind in "iu", "Expected native Quad9 node IDs")
    order = np.argsort(ids)
    idx = np.searchsorted(ids[order], connectivity)
    require(np.all(idx < len(ids)) and np.array_equal(ids[order[idx]], connectivity), "Unknown Quad9 node ID")
    require(np.all(np.diff(np.sort(connectivity, axis=1), axis=1) != 0), "Repeated node in a Quad9")
    return order[idx]


def exterior_edges(cells):
    edges = cells[:, ((0, 4, 1), (1, 5, 2), (2, 6, 3), (3, 7, 0))].reshape(-1, 3)
    keys = np.sort(edges[:, (0, 2)], axis=1)
    order = np.lexsort((keys[:, 1], keys[:, 0]))
    same = np.all(keys[order[1:]] == keys[order[:-1]], axis=1)
    require(not np.any(same[:-1] & same[1:]), "Non-manifold Quad9 edge")
    require(np.all(edges[order[1:][same], 1] == edges[order[:-1][same], 1]), "Nonconforming Quad9 edge")
    exterior = ~(np.r_[False, same] | np.r_[same, False])
    return edges[order[exterior]]


def check_domain(rz, cells, fixed, u, a, plane_z, tol, q):
    require(np.min(rz[:, 0]) >= -tol and np.min(rz[:, 1] - plane_z) >= -tol,
            "Expected an upper meridian with nonnegative radii")
    edges = exterior_edges(cells)
    on_plane = np.abs(rz[:, 1] - plane_z) <= tol
    cut = np.all(on_plane[edges], axis=1)
    require(np.all(q[edges[~cut]] == 0), "Virtual extension reaches an exterior boundary off the crack plane")
    cut_edges = edges[cut]
    tips = np.flatnonzero(on_plane & (np.abs(rz[:, 0] - a) <= tol))
    require(len(tips) == 1, "Expected one circular front node on this meridian")
    tip = tips[0]
    adjacent = cut_edges[np.any(cut_edges[:, (0, 2)] == tip, axis=1)]
    require(len(adjacent) == 2 and np.min(rz[adjacent, 0]) < a-tol and np.max(rz[adjacent, 0]) > a+tol,
            "Front must join a crack lip and a ligament at an exterior edge endpoint")
    active = np.any(q != 0, axis=1)
    ligament = on_plane & (rz[:, 0] >= a-tol)
    require(not np.any(fixed[active, 0]) and np.array_equal(fixed[active, 1], ligament[active]),
            "Expected only normal ligament constraints in the extension domain")
    displacement_roundoff = 128 * np.finfo(float).eps * max(1., np.abs(u).max())
    require(np.max(np.abs(u[active & ligament, 1])) <= displacement_roundoff,
            "Nonzero prescribed normal ligament displacement")


def measure(field, request, prefix=""):
    ids = np.asarray(field[prefix + "node_ids"])
    cells = field_rows(ids, np.asarray(field[prefix + "quad9_node_ids"]))
    xyz = np.asarray(field[prefix + "coordinates_mm"], dtype=float)
    u = np.asarray(field[prefix + "displacement_rz_mm"], dtype=float)
    temp = np.asarray(field[prefix + "temperature_C"], dtype=float)
    fixed = np.asarray(field[prefix + "displacement_fixed_mask"])
    require(xyz.shape == (len(ids), 3) and u.shape == (len(ids), 2) and temp.shape == (len(ids),)
            and all(np.isfinite(v).all() for v in (xyz, u, temp)), "Invalid nodal coordinates, displacement or temperature")
    require(fixed.shape == u.shape and np.isin(fixed, [0, 1]).all(), "Invalid prescribed-DOF mask")
    young, nu, alpha, tref = [float(request[k]) for k in
                              ("young_MPa", "poisson", "alpha_per_K", "stress_free_temperature_C")]
    require(np.isfinite([young, nu, alpha, tref]).all() and young > 0 and -1 < nu < .5, "Invalid isotropic material")
    a, z = float(request["front_radius_mm"]), float(request["plane_z_mm"])
    tol = float(request.get("coordinate_tolerance_mm", 1e-7))
    require(np.isfinite([a, z, tol]).all() and 0 < tol < a, "Invalid front or coordinate tolerance")
    require(np.all(np.abs(xyz[:, 1]) <= tol), "Expected Cartesian (r,0,z) coordinates in mm")
    crowns = np.asarray(request["crowns_mm"], dtype=float)
    require(crowns.ndim == 2 and crowns.shape[1] == 2 and len(crowns) > 0 and np.isfinite(crowns).all(),
            "Expected finite inner/outer crown pairs")
    inner, outer = crowns.T
    require(np.all((inner >= 0) & (inner < outer) & (outer < a)), "Crowns must stay inside the radial axis clearance")
    rz = xyz[:, (0, 2)]
    distance = np.hypot(rz[:, 0] - a, rz[:, 1] - z)
    fade = np.clip((distance[:, None] - inner) / (outer - inner), 0., 1.)
    q = 1 - fade**3 * (10 - 15*fade + 6*fade**2)
    check_domain(rz, cells, fixed.astype(bool), u, a, z, tol, q)
    # Q2 interpolation has compact support wherever all nine nodal coefficients vanish.
    cells = cells[np.any(q[cells] != 0, axis=(1, 2))]
    coords, disp, thermal, weights = rz[cells], u[cells], (temp-tref)[cells], q[cells]
    order = request.get("quadrature_order", 9)
    require(isinstance(order, int) and order >= 2, "Invalid quadrature order")
    points, gauss = get_quadrature(RefQuad, order)
    element = ElementQuad2()
    basis = [element.lbasis(points, i) for i in range(9)]
    shapes = np.stack([v for v, _ in basis], axis=1)
    derivatives = np.stack([d.T for _, d in basis], axis=1)
    sums = np.zeros((len(crowns), len(TERM_NAMES)))
    for n, dn, w in zip(shapes, derivatives, gauss):
        jac = coords.transpose(0, 2, 1) @ dn
        det = np.linalg.det(jac)
        r = n @ coords[:, :, 0].T
        require(np.all(det > 0) and np.all(r > 0), "Invalid physical Quad9 Jacobian or radius in the integration domain")
        grad = dn @ np.linalg.inv(jac)
        du = disp.transpose(0, 2, 1) @ grad
        grad_u = np.zeros((len(cells), 3, 3))
        grad_u[:, :2, :2] = du
        grad_u[:, 2, 2] = (disp[:, :, 0] @ n) / r
        dq = weights.transpose(0, 2, 1) @ grad
        dtemp_dr = np.sum(thermal * grad[:, :, 0], axis=1)
        terms = domain_densities(grad_u, thermal @ n, dtemp_dr, r, n @ weights, dq[:, :, 0], dq[:, :, 1], young, nu, alpha)
        ring_volume = 2 * np.pi * r * det * w
        for k, density in enumerate(terms):
            sums[:, k] += ring_volume @ density
    area_rate = 2 * np.pi * a
    normalized = 2 * sums / area_rate
    require(np.isfinite(normalized).all(), "Non-finite thermal domain integral")
    paths = [dict(inner_mm=float(lo), outer_mm=float(hi), signed_terms_N_per_mm=dict(zip(TERM_NAMES, terms.tolist())),
                  G_N_per_mm=float(terms.sum())) for (lo, hi), terms in zip(crowns, normalized)]
    return dict(crowns=paths, signed_mean_G_N_per_mm=float(normalized.sum(axis=1).mean()), reflection_factor=2,
                projected_area_rate_mm=area_rate, nodes=len(ids), active_elements=len(cells), gauss_points=len(gauss),
                integration_measure="2*pi*r*dr*dz over the upper meridian; unit outward radial advance",
                material={"young_MPa":young, "poisson":nu, "alpha_per_K":alpha, "stress_free_temperature_C":tref})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("field", type=Path)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--prefix", default="", help="Optional prefix of all nodal and connectivity arrays")
    args = parser.parse_args()
    request = json.loads(args.request.read_text(encoding="utf-8-sig"))
    with np.load(args.field, allow_pickle=False) as field:
        result = measure(field, request, args.prefix)
    result["source"] = {"field":str(args.field.resolve()), "field_sha256":digest(args.field), "prefix":args.prefix,
                        "request":str(args.request.resolve()), "request_sha256":digest(args.request)}
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")


if __name__ == "__main__":
    main()
