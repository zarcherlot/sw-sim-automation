"""Recover pointwise J at interior stations of a planar quarter-ellipse in a symmetric Tet10 solid."""
import argparse
import json
from pathlib import Path

import numpy as np
from scipy.integrate import quad_vec
from scipy.optimize import brentq, root
from scipy.special import ellipeinc

from audit_tet10_jacobians import EDGES, gradients
from crack_opening import point_rows, unit_vector
from planar_displacement import digest, require


def vector3(value, name):
    v = np.asarray(value, dtype=float)
    require(v.shape == (3,) and np.isfinite(v).all(), f"Expected three finite coordinates for {name}")
    return v


class QuarterEllipse:
    def __init__(self, spec):
        self.center = vector3(spec["center_mm"], "ellipse center")
        self.a = vector3(spec["start_axis_mm"], "start semiaxis")
        self.b = vector3(spec["end_axis_mm"], "end semiaxis")
        self.normal = unit_vector(spec["upper_normal"], "Upper crack-face normal")
        self.la, self.lb = np.linalg.norm(self.a), np.linalg.norm(self.b)
        require(min(self.la, self.lb) > 0, "Ellipse semiaxes must be nonzero")
        axes = np.stack((self.a / self.la, self.b / self.lb, self.normal))
        require(np.allclose(axes @ axes.T, np.eye(3), rtol=0, atol=1e-8), "Ellipse axes and opening must be orthogonal")

    def arc(self, theta):
        return self.lb * ellipeinc(theta, 1 - (self.la / self.lb)**2)

    def point(self, theta):
        return self.center + self.a * np.cos(theta) + self.b * np.sin(theta)

    def frame(self, theta):
        derivative = -self.a * np.sin(theta) + self.b * np.cos(theta)
        speed = np.linalg.norm(derivative)
        outward = self.a * (np.cos(theta) / self.la**2) + self.b * (np.sin(theta) / self.lb**2)
        return outward / np.linalg.norm(outward), derivative / speed, speed


def clearance(tip, growth, tangent, opening, walls, radius, halfwidth):
    """Support function of a solid circular cylinder, evaluated on supplied supporting half-spaces."""
    result = []
    require(walls, "Supply the exterior walls or conservative supporting planes near the domain")
    for wall in walls:
        n = unit_vector(wall["inward_normal"], "Interior half-space normal")
        signed = float((tip - vector3(wall["point_mm"], "wall point")) @ n)
        require(signed > 0, f"Front station is outside the material half-space for {wall['name']}")
        lower = signed - radius * np.hypot(n @ growth, n @ opening) - halfwidth * abs(n @ tangent)
        require(lower > 0, f"Integration support meets exterior wall {wall['name']}")
        closing_rate = float(n @ growth)
        result.append(dict(wall=wall["name"], domain_clearance_lower_bound_mm=float(lower),
                           rear_ray_plane_intersection_mm=signed / closing_rate if closing_rate > 1e-14 else None))
    return result


def quadratic_bounds(points, edges):
    """Bézier control hull bounds a quadratic simplex, even if a mid-edge node is off its chord."""
    corners = points[:, :points.shape[1]-len(edges)]
    edge = np.asarray(edges)
    controls = 2*points[:, corners.shape[1]:] - .5*(corners[:, edge[:, 0]] + corners[:, edge[:, 1]])
    return np.minimum(corners.min(axis=1), controls.min(axis=1)), np.maximum(corners.max(axis=1), controls.max(axis=1))


def tri6_shape(st):
    l = np.array([1.-st.sum(), st[0], st[1]])
    dl = np.array([[-1., -1.], [1., 0.], [0., 1.]])
    a, b = [0, 1, 2], [1, 2, 0]
    return (np.r_[l*(2*l-1), 4*l[a]*l[b]],
            np.vstack(((4*l-1)[:, None]*dl, 4*(l[a, None]*dl[b]+l[b, None]*dl[a]))))


def lip_trace(points, u, triangles, tip, growth, tangent, opening, radii, walls, tolerance):
    """Invert actual planar Tri6 faces along the rear ray. Do not extrapolate beyond a face."""
    radii = np.asarray(radii, dtype=float)
    require(radii.ndim == 1 and len(radii) and np.isfinite(radii).all() and (radii > 0).all(), "Expected positive rear-ray radii")
    require(np.max(np.abs((points[triangles.ravel()]-tip) @ opening)) <= tolerance, "Selected lip is off its plane")
    uv = ((points-tip) @ np.stack((growth, tangent)).T)[triangles]
    lo, hi = quadratic_bounds(uv, ((0, 1), (1, 2), (2, 0)))
    trace = []
    for r in radii:
        require(all(w["rear_ray_plane_intersection_mm"] is None or r < w["rear_ray_plane_intersection_mm"] for w in walls),
                "Opening sample meets an exterior wall on the rear ray")
        target = np.array([-r, 0.])
        candidates = np.where(np.all((lo-tolerance <= target) & (target <= hi+tolerance), axis=1))[0]
        matches = []
        for i in candidates:
            local = uv[i]-target
            def residual(st):
                return tri6_shape(st)[0] @ local
            fit = root(residual, [1/3, 1/3], jac=lambda st: local.T @ tri6_shape(st)[1], tol=1e-11)
            if np.min(np.r_[fit.x, 1-fit.x.sum()]) < -1e-8 or np.linalg.norm(residual(fit.x)) > tolerance:
                continue
            shape = tri6_shape(fit.x)[0]
            matches.append((int(i), float(shape @ (u[triangles[i]] @ opening))))
        require(matches, f"No upper lip face contains the sample at r={r:g} mm")
        require(np.ptp([v for _, v in matches]) <= tolerance, "Overlapping crack faces have inconsistent openings")
        trace.append(dict(r_mm=float(r), point_mm=(tip-r*growth).tolist(), upper_u_mm=matches[0][1], tri6_row=matches[0][0]))
    sign = np.sign([row["upper_u_mm"] for row in trace])
    require(abs(sign[0]) == 1 and np.all(sign == sign[0]), "Unresolved opening sign across the physical sampling window")
    return trace, float(sign[0])


def check_lip_and_front(points, cells, lip, front_nodes, curve, tol):
    """Match the selected lip to exterior volume faces and its front to an ordered boundary chain."""
    front = np.asarray(front_nodes)
    require(front.ndim == 1 and front.dtype.kind in "iu" and len(front) >= 3 and
            front.min() >= 0 and front.max() < len(points) and len(np.unique(front)) == len(front),
            "Expected distinct front-node row indices")

    def face_edges(tri):
        return {(min(a, b), max(a, b)): mid for a, b, mid in
                ((tri[0], tri[1], tri[3]), (tri[1], tri[2], tri[4]), (tri[2], tri[0], tri[5]))}

    faces = {tuple(sorted(tri[:3])): face_edges(tri) for tri in lip}
    require(len(faces) == len(lip), "Repeated lip face")
    count = dict.fromkeys(faces, 0)
    on_lip = np.zeros(len(points), dtype=bool)
    on_lip[lip[:, :3].ravel()] = True
    edge_index = {tuple(sorted(edge)): 4+i for i, edge in enumerate(EDGES)}
    for a, b, c in ((0, 1, 2), (0, 1, 3), (0, 2, 3), (1, 2, 3)):
        local = [a, b, c] + [edge_index[tuple(sorted(edge))] for edge in ((a, b), (b, c), (c, a))]
        for tri in cells[np.all(on_lip[cells[:, [a, b, c]]], axis=1)][:, local]:
            key = tuple(sorted(tri[:3]))
            if key in faces:
                require(faces[key] == face_edges(tri), "Lip and volume disagree on Tet10 edge nodes")
                count[key] += 1
    require(all(n == 1 for n in count.values()), "Each lip Tri6 must be an actual exterior face of exactly one Tet10")

    perimeter = {}
    for edges in faces.values():
        for key, mid in edges.items():
            prior_mid, n = perimeter.get(key, (mid, 0))
            require(mid == prior_mid and n < 2, "Nonconforming or nonmanifold lip face selection")
            perimeter[key] = (mid, n+1)
    ids = set(front)
    chain = [(a, mid, b) for (a, b), (mid, n) in perimeter.items() if n == 1 and {a, mid, b} <= ids]
    require(chain and set(np.ravel(chain)) == ids, "Front nodes must describe complete edges on the lip perimeter")
    xi = points[front]-curve.center
    theta = np.clip(np.arctan2(xi @ curve.b / curve.lb**2, xi @ curve.a / curve.la**2), 0, np.pi/2)
    order = np.argsort(theta)
    ordered = front[order]
    require(len(ordered) == 2*len(chain)+1 and
            {tuple(sorted(e)) for e in chain} == {tuple(sorted(ordered[i:i+3])) for i in range(0, len(ordered)-1, 2)} and
            set(ordered[1::2]) == {mid for _, mid, _ in chain}, "Disconnected or misordered elliptical front")
    predicted = curve.center + np.cos(theta)[:, None]*curve.a + np.sin(theta)[:, None]*curve.b
    deviation = float(np.max(np.linalg.norm(points[front]-predicted, axis=1)))
    require(deviation <= tol and np.linalg.norm(points[ordered[0]]-curve.point(0)) <= tol and
            np.linalg.norm(points[ordered[-1]]-curve.point(np.pi/2)) <= tol, "Supplied quarter ellipse differs from the mesh front")
    return dict(lip_tri6_count=len(lip), front_edges=len(chain), maximum_front_node_deviation_mm=deviation)


def volume_density(x, body):
    if body["kind"] == "zero":
        return np.zeros_like(x)
    require(body["kind"] == "centrifugal", "Expected zero or steady centrifugal body force")
    axis = unit_vector(body["axis"], "Rotation axis")
    delta = x-vector3(body["axis_point_mm"], "axis point")
    rho, omega = body["density_kg_m3"], body["omega_rad_s"]
    require(np.isfinite(rho) and rho > 0 and np.isfinite(omega), "Invalid centrifugal density or speed")
    return (rho*omega**2/1e12) * (delta-(delta @ axis)[..., None]*axis)


def check_mirror_plane(points, curve, body, tolerance):
    height = (points-curve.center) @ curve.normal
    require(height.min() >= -tolerance and height.max() > tolerance,
            "The mirror integral requires the upper half-mesh on the stated side of the crack plane")
    if body["kind"] != "centrifugal" or body["omega_rad_s"] == 0:
        return
    axis = unit_vector(body["axis"], "Rotation axis")
    parallel = abs(axis @ curve.normal) < 1e-8
    perpendicular = np.linalg.norm(np.cross(axis, curve.normal)) < 1e-8
    offset = (vector3(body["axis_point_mm"], "axis point")-curve.center) @ curve.normal
    require(perpendicular or (parallel and abs(offset) <= tolerance),
            "Centrifugal loading must be invariant under reflection in the crack plane")


def weights(xi, eta, axial, r, h):
    v = np.maximum(0., 1-(xi**2+eta**2)/r**2)
    a = np.pi*np.clip(axial/h, -1, 1)
    inside = abs(axial) < h
    front = inside*(1+np.cos(a))/2
    dfront = -inside.astype(float)*np.sin(a)*np.pi/(2*h)
    return v, front, dfront


def front_matrix(curve, tip, tangent, growth, s, theta, r, h):
    # Projection on the station tangent is monotone along this quarter ellipse.
    def axial(v):
        return (curve.point(v)-tip) @ tangent
    ends = 0., np.pi/2
    for end in ends:
        require(abs(axial(end)) > h or abs((curve.point(end)-tip) @ growth) > r, "Integration support touches a front endpoint")
    low = brentq(lambda v: axial(v)+h, *ends) if axial(0) < -h else 0.
    high = brentq(lambda v: axial(v)-h, *ends) if axial(ends[1]) > h else ends[1]

    def projected_moments(v):
        ng, _, speed = curve.frame(v)
        tau = axial(v)
        radial, along, _ = weights((curve.point(v)-tip) @ growth, 0., np.float64(tau), r, h)
        a, b = tau/h, (curve.arc(v)-s)/h
        return speed*(ng @ growth)*radial**2*along*np.outer([1., a, a*a], [1., b, b*b])

    return quad_vec(projected_moments, low, high, points=[theta], epsabs=1e-11, epsrel=1e-10)[0]


def domain(points, cells, u, curve, s, tip, theta, growth, tangent, windows, material, body, order):
    from skfem import ElementTetP2
    from skfem.quadrature import get_quadrature

    q, w = get_quadrature(ElementTetP2(), order)
    l = np.column_stack((1-q.sum(axis=0), q.T))
    shape = np.column_stack((l*(2*l-1), *[4*l[:, a]*l[:, b] for a, b in EDGES]))
    parent_gradient = gradients(l)
    young, nu = material
    mu = young/(2*(1+nu))
    lam = young*nu/((1+nu)*(1-2*nu))
    opening = curve.normal
    projected = (points-tip) @ np.stack((growth, opening, tangent)).T
    bound = np.max(windows, axis=0)[[0, 0, 1]]
    total = np.zeros((len(windows), 3))
    body_work = np.zeros_like(total)
    sampled = 0
    for start in range(0, len(cells), 384):
        c = cells[start:start+384]
        lo, hi = quadratic_bounds(projected[c], EDGES)
        c = c[np.all((lo <= bound) & (hi >= -bound), axis=1)]
        if not len(c):
            continue
        sampled += len(c)
        x = points[c]
        dx = x-x[:, :1]
        jac = np.einsum("eik,qij->eqkj", dx, parent_gradient, optimize=True)
        det = np.linalg.det(jac)
        orientation = np.sign(np.linalg.det(dx[:, 1:4]))
        require(np.all(det*orientation[:, None] > 0), "Folded or degenerate Tet10 at an integration point")
        dw = 2 * np.abs(det) * w  # mirrored half-volume
        g = parent_gradient[None] @ np.linalg.inv(jac)
        gu = (u[c]-u[c[:, :1]]).transpose(0, 2, 1)[:, None] @ g
        eps = .5*(gu+gu.swapaxes(2, 3))
        sig = 2*mu*eps + lam*np.trace(eps, axis1=2, axis2=3)[..., None, None]*np.eye(3)
        energy = .5*(eps*sig).sum(axis=(2, 3))
        ug = gu @ growth
        flux = np.einsum("eqij,eqi->eqj", sig, ug) - energy[..., None]*growth
        xq = shape @ dx + x[:, :1]
        force_work = (volume_density(xq, body)*ug).sum(axis=2)
        xi, eta, tau = ((xq-tip) @ np.stack((growth, opening, tangent)).T).transpose(2, 0, 1)
        for k, (r, h) in enumerate(windows):
            radial, along, dalong = weights(xi, eta, tau, r, h)
            base = radial**2*along
            dr = (-4*radial/r**2)[..., None]*(xi[..., None]*growth+eta[..., None]*opening)
            dq = dr*along[..., None] + (radial**2*dalong)[..., None]*tangent
            main = (flux*dq).sum(axis=2)
            longitudinal = (flux @ tangent)*base
            a = tau/h
            for j, (poly, slope) in enumerate(((1., 0.), (a, 1/h), (a*a, 2*a/h))):
                body_term = force_work*base*poly*dw
                body_work[k, j] += body_term.sum()
                total[k, j] += ((main*poly+longitudinal*slope)*dw-body_term).sum()
    require(sampled > 0, "Empty integration domain")
    results = []
    for (r, h), efforts, body_term in zip(windows, total, body_work):
        matrix = front_matrix(curve, tip, tangent, growth, s, theta, r, h)
        require(np.isfinite(matrix).all() and np.linalg.cond(matrix) < 1e10, "Ill-conditioned local crack-front reconstruction")
        coeff = np.linalg.solve(matrix, efforts)
        require(np.isfinite(coeff).all() and coeff[0] > 0, "Unresolved positive energy release at the station")
        results.append(dict(radius_mm=float(r), tangent_halfwidth_mm=float(h), front_moment_matrix_mm=matrix.tolist(),
                            configurational_integrals_N=efforts.tolist(), subtracted_body_terms_N=body_term.tolist(),
                            local_J_coefficients_N_per_mm=coeff.tolist(), J_N_per_mm=float(coeff[0])))
    return results


def measure(field, spec):
    points = np.asarray(field["points"], dtype=float)
    u = np.asarray(field["displacement"], dtype=float)
    require(points.ndim == 2 and points.shape[1] == 3 and points.shape == u.shape and
            np.isfinite(points).all() and np.isfinite(u).all(), "Expected finite coordinates and displacement in mm")
    cells = np.asarray(field["tetra10"])
    require(cells.ndim == 2 and cells.shape[1] == 10 and len(cells) > 0 and cells.dtype.kind in "iu" and
            cells.min() >= 0 and cells.max() < len(points) and np.all(np.diff(np.sort(cells, axis=1), axis=1) > 0),
            "Invalid zero-based Tet10 connectivity")
    lip = point_rows(field["free_lip_tri6"], None, len(points))
    curve = QuarterEllipse(spec["front"])
    young, nu = spec["young_MPa"], spec["poisson"]
    require(np.isfinite(young) and young > 0 and np.isfinite(nu) and -1 < nu < .5, "Invalid isotropic material")
    order = spec.get("quadrature_order", 7)
    require(type(order) is int and order > 0, "Invalid integration order")
    tol = spec.get("coordinate_tol_mm", 1e-7)
    require(np.isfinite(tol) and tol > 0, "Invalid geometric sampling tolerance")
    check_mirror_plane(points, curve, spec["body_force"], tol)
    front_tol = spec.get("front_tol_mm", tol)
    require(np.isfinite(front_tol) and front_tol > 0, "Invalid front tolerance")
    topology = check_lip_and_front(points, cells, lip, field["front_nodes"], curve, front_tol)
    length = curve.arc(np.pi/2)
    results = []
    require(spec["stations"], "Supply at least one observation station")
    for station in spec["stations"]:
        s = float(station["s_mm"])
        require(0 < s < length, "Station must be interior to the front")
        theta = brentq(lambda v: curve.arc(v)-s, 0., np.pi/2, xtol=1e-14)
        tip = curve.point(theta)
        growth, tangent, _ = curve.frame(theta)
        windows = np.asarray(station["windows_mm"], dtype=float)
        require(windows.ndim == 2 and len(windows) and windows.shape[1] == 2 and np.isfinite(windows).all() and
                (windows > 0).all(), "Supply positive radius and tangent half-width for each integration window")
        walls = [clearance(tip, growth, tangent, curve.normal, spec["walls"], r, h) for r, h in windows]
        samples, sign = lip_trace(points, u, lip, tip, growth, tangent, curve.normal,
                                  station["opening_radii_mm"], walls[0], tol)
        eprime = young/(1-nu**2)
        for sample in samples:
            sample["raw_COD_K_MPa_sqrt_m"] = float(eprime*sample["upper_u_mm"]*np.sqrt(2*np.pi/sample["r_mm"])/(4*np.sqrt(1000)))
        values = domain(points, cells, u, curve, s, tip, theta, growth, tangent, windows, (young, nu), spec["body_force"], order)
        for v, distances in zip(values, walls):
            v["walls"] = distances
            v["K_I_MPa_sqrt_mm"] = float(sign*np.sqrt(eprime*v["J_N_per_mm"]))
            v["K_I_MPa_sqrt_m"] = v["K_I_MPa_sqrt_mm"]/np.sqrt(1000.)
        results.append(dict(s_mm=s, theta_rad=theta, tip_mm=tip.tolist(), growth=growth.tolist(), tangent=tangent.tolist(),
                            upper_normal=curve.normal.tolist(), opening_samples=samples, windows=values))
    return dict(total_front_length_mm=float(length), quadrature_order=order, topology=topology, stations=results)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("field", type=Path)
    cli.add_argument("request", type=Path)
    cli.add_argument("new_report", type=Path)
    args = cli.parse_args()
    spec = json.loads(args.request.read_text(encoding="utf-8-sig"))
    with np.load(args.field, allow_pickle=False) as field:
        report = measure(field, spec)
    report.update(field_sha256=digest(args.field), request_sha256=digest(args.request))
    with args.new_report.open("x", encoding="utf-8") as f:
        json.dump(report, f, indent=2, allow_nan=False)
        f.write("\n")


if __name__ == "__main__":
    main()
