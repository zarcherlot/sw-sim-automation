"""Steady conduction on a straight-sided Tet10 solid and thermal field postprocessing.

Bind the full exterior to CAD-face node sets. Integrate surface exchange with
prescribed environments and report signed Fourier fluxes and thermal reactions.
Black surface-pair postprocessing also accepts curved native Tet10 meshes.
"""
import argparse
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path

import numpy as np
from scipy import sparse
from scipy.constants import Stefan_Boltzmann
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import spsolve

from ambient_radiation import AmbientQuadrature, solve_radiation
from planar_displacement import QUADRATURE as TRI_QUADRATURE
from solid_buckling import EDGES, TRIANGLES, index_tet10_connectivity, index_tet10_tables, locate_ids, require, shape_gradient
from triangle_shape import EDGES as TRI_EDGES, shape as triangle_shape


FACE_SLOTS = np.array([
    [*corners, *(4 + EDGES.index(tuple(sorted((corners[a], corners[b])))) for a, b in TRI_EDGES)]
    for corners in TRIANGLES
])


def read_tables(node_bytes, element_bytes, *, curved_native=False):
    def table(data):
        stream = io.BytesIO(data)
        header = stream.readline().decode("utf-8-sig").strip().split(",")
        return header, np.loadtxt(stream, delimiter=",", ndmin=2)

    nh, nodes = table(node_bytes)
    eh, elements = table(element_bytes)
    require(nodes.shape[1] == len(nh) == 4 and elements.shape[1] == len(eh), "CSV header/data widths differ")
    if nh == ["id", "x_m", "y_m", "z_m"]:
        nodes[:, 1:] *= 1000
    else:
        require(nh == ["id", "x_mm", "y_mm", "z_mm"], "Expected coordinates explicitly in m or mm")
    canonical = ["id", *(f"n{i}" for i in range(1, 11))]
    raw = ["id", *(f"raw_{i}" for i in range(1, 16))]
    require(eh in (canonical, raw), "Expected ten Tet10 nodes or a full 16-field native element row")
    if curved_native:
        from audit_tet10_jacobians import EDGES as native_edges, order_tets
        ids, xyz_mm, _, raw_tet = index_tet10_connectivity(nodes, elements[:, :11])
        native_tet, precision = order_tets(xyz_mm, raw_tet)
        columns = [0, 1, 2, 3, *(4 + native_edges.index(edge) for edge in EDGES)]
        tet = native_tet[:, columns]
    else:
        ids, xyz_mm, _, tet, precision = index_tet10_tables(nodes, elements[:, :11])
    return ids, xyz_mm / 1000, tet, precision


def exterior_topology(tet):
    edge_nodes = tet[:, np.asarray(EDGES)]
    keys = np.sort(edge_nodes, axis=2).reshape(-1, 2)
    _, first, inverse = np.unique(keys, axis=0, return_index=True, return_inverse=True)
    mids = tet[:, 4:].ravel()
    require(np.array_equal(mids, mids[first][inverse.ravel()]), "Inconsistent midside node on a shared edge")
    require(np.unique(mids[first]).size == len(first) and not np.intersect1d(tet[:, :4], mids).size,
            "A midside node is reused by another edge or corner")

    corners = tet[:, TRIANGLES].reshape(-1, 3)
    _, first, inverse, counts = np.unique(np.sort(corners, axis=1), axis=0, return_index=True,
                                         return_inverse=True, return_counts=True)
    inverse = inverse.ravel()
    require(counts.max() <= 2, "Nonmanifold tetrahedral face")
    indices = np.arange(len(corners))
    pair = indices[indices != first[inverse]]
    neighbors = sparse.coo_matrix((np.ones(len(pair)), (pair // 4, first[inverse[pair]] // 4)),
                                  shape=(len(tet), len(tet)))
    _, labels = connected_components(neighbors, directed=False)
    owners, sides = np.divmod(indices[counts[inverse] == 1], 4)
    tri = tet[owners[:, None], FACE_SLOTS[sides]]
    return tri, owners, sides, labels


def exterior(tet, with_owners=False):
    tri, owners, sides, labels = exterior_topology(tet)
    require(labels.max() == 0, "Expected one face-connected solid")
    return (tri, owners, sides) if with_owners else tri


def local_matrix(conn, blocks, n):
    width = conn.shape[1]
    return sparse.coo_matrix((blocks.ravel(), (np.repeat(conn, width, axis=1).ravel(),
                             np.tile(conn, (1, width)).ravel())), shape=(n, n)).tocsr()


def conduction(xyz, tet, k):
    points = xyz[tet]
    # Relative coordinates avoid loss of precision for solids far from the global origin.
    points = points - points[:, :1]
    orientation = np.sign(np.linalg.det(points[:, 1:4]))
    local = np.zeros((len(tet), 10, 10))
    volume, min_det = 0., np.inf
    nodes, weights = np.polynomial.legendre.leggauss(3)
    nodes, weights = (nodes + 1) / 2, weights / 2
    for i, r in enumerate(nodes):
        for j, s in enumerate(nodes):
            for m, t in enumerate(nodes):
                l = np.array([(1-r)*(1-s)*(1-t), r, (1-r)*s, (1-r)*(1-s)*t])
                dn = shape_gradient(l)
                jac = points.transpose(0, 2, 1) @ dn
                det = orientation * np.linalg.det(jac)
                require(np.all(det > 0), "Degenerate or folded Tet10 element")
                dv = weights[i]*weights[j]*weights[m]*(1-r)**2*(1-s)*det
                grad = dn @ np.linalg.inv(jac)
                local += (k*dv)[:, None, None] * (grad @ grad.transpose(0, 2, 1))
                volume += dv.sum()
                min_det = min(min_det, det.min())
    return local_matrix(tet, local, len(xyz)), float(volume), float(min_det)


def surface_rule(points, rule):
    relative = points - points[:, :1]
    orientation = np.cross(relative[:, 1], relative[:, 2])
    for r, s, weight in rule:
        bary = np.array([1-r-s, r, s])
        n, dn = triangle_shape(bary, 6)
        jac = relative.transpose(0, 2, 1) @ dn
        cross = np.cross(jac[:, :, 0], jac[:, :, 1])
        require(np.all(np.einsum("ij,ij->i", cross, orientation) > 0), "Degenerate or folded Tri6 face")
        yield bary, n, cross, .5*weight


def surface_mass(points):
    mass = np.zeros((len(points), 6, 6))
    for _, n, cross, weight in surface_rule(points, TRI_QUADRATURE):
        da = weight*np.linalg.norm(cross, axis=1)
        mass += da[:, None, None]*np.outer(n, n)
    return mass


def number(value, name):
    require(type(value) in (int, float) and np.isfinite(value), f"Expected a finite number for {name}")
    return float(value)


@dataclass
class Face:
    name: str
    kind: str
    nodes: np.ndarray
    tri: np.ndarray
    mass: np.ndarray
    weights: np.ndarray
    area: float
    h: float
    temperature: float | None
    exterior_rows: np.ndarray
    emissivity: float
    view_factor: float


def select_exterior(ids, tri, spec):
    name = spec["id"]
    raw_ids = np.asarray(spec["native_node_ids"])
    require(raw_ids.ndim == 1 and np.issubdtype(raw_ids.dtype, np.integer) and
            len(raw_ids) == len(np.unique(raw_ids)), f"Expected unique integer node IDs on {name}")
    nodes = np.sort(locate_ids(ids, raw_ids))
    mask = np.zeros(len(ids), dtype=bool)
    mask[nodes] = True
    selected = np.all(mask[tri], axis=1)
    require(selected.any() and np.array_equal(np.unique(tri[selected]), nodes), f"Incomplete CAD face or node set on {name}")
    return nodes, selected


def bind_faces(ids, xyz, tri, specs, cad_tol):
    all_covered = np.zeros(len(tri), dtype=bool)
    faces = {}
    for spec in specs:
        name, kind = spec["id"], spec["type"]
        require(isinstance(name, str) and name and name not in faces, "CAD face IDs must be unique")
        thermal_keys = {"temperature": {"temperature_K"}, "convection": {"ambient_K", "h_W_m2K"},
                        "radiation_to_ambient": {"ambient_K", "emissivity", "view_factor"}, "insulated": set()}
        require(kind in thermal_keys, f"Unknown thermal boundary type on {name}")
        require(set(spec)-{"id", "type", "native_node_ids", "cad_area_m2"} == thermal_keys[kind],
                f"Incorrect thermal properties for {name}")
        nodes, selected = select_exterior(ids, tri, spec)
        require(not np.any(all_covered & selected), f"Overlapping exterior face selection on {name}")
        all_covered |= selected
        local_tri = tri[selected]
        mass = surface_mass(xyz[local_tri])
        # Partition of unity gives integral(N_i) from each consistent face-mass row.
        weights = mass.sum(axis=2)
        area = float(weights.sum())
        if "cad_area_m2" in spec:
            cad = number(spec["cad_area_m2"], "cad_area_m2")
            require(cad > 0 and abs(area-cad) <= cad_tol*cad, f"Selected mesh area differs from CAD on {name}")
        temperature = None
        h = 0.
        emissivity = view_factor = 0.
        if kind != "insulated":
            key = "temperature_K" if kind == "temperature" else "ambient_K"
            temperature = number(spec[key], key)
            require(temperature >= 0, "Expected absolute temperature in K")
        if kind == "convection":
            h = number(spec["h_W_m2K"], "h_W_m2K")
            require(h > 0, "Expected positive film coefficient")
        if kind == "radiation_to_ambient":
            emissivity = number(spec["emissivity"], "emissivity")
            view_factor = number(spec["view_factor"], "view_factor")
            require(0 <= emissivity <= 1 and 0 <= view_factor <= 1,
                    "Emissivity and view factor must lie in [0,1]")
        faces[name] = Face(name, kind, nodes, local_tri, mass, weights, area, h, temperature,
                           np.flatnonzero(selected), emissivity, view_factor)
    require(all_covered.all(), "Unassigned exterior faces; include the insulated face node sets")
    return faces


def radiating_surface_quadrature(xyz, faces, sigma):
    radiating = [f for f in faces.values() if f.kind == "radiation_to_ambient"]
    if not radiating:
        return None
    # T^4 times a quadratic test function has degree ten on an affine Tri6.
    uv, weights = np.polynomial.legendre.leggauss(6)
    uv, weights = (uv+1)/2, weights/2
    rule = [(u, (1-u)*v, 2*(1-u)*wu*wv) for u, wu in zip(uv, weights) for v, wv in zip(uv, weights)]
    columns, values, areas, coefficients, ambients = [], [], [], [], []
    first, groups = 0, {}
    for face in radiating:
        basis, da = [], []
        for _, n, cross, weight in surface_rule(xyz[face.tri], rule):
            basis.append(n)
            da.append(weight*np.linalg.norm(cross, axis=1))
        # Row order is triangle then quadrature point; each row interpolates six nodes.
        size = (len(face.tri), len(rule), 6)
        columns.append(np.broadcast_to(face.tri[:, None, :], size).ravel())
        values.append(np.broadcast_to(basis, size).ravel())
        area = np.array(da).T.ravel()
        areas.append(area)
        coefficients.append(sigma*face.emissivity*face.view_factor*area)
        ambients.append(np.full(len(area), face.temperature))
        groups[face.name] = slice(first, first+len(area))
        first += len(area)
    basis = sparse.csr_matrix((np.concatenate(values), np.concatenate(columns), 6*np.arange(first+1)),
                              shape=(first, len(xyz)))
    return AmbientQuadrature(basis, np.concatenate(areas), np.concatenate(coefficients), np.concatenate(ambients), groups)


def surface_fourier(xyz, tet, owners, sides, face, theta, k):
    """Integrate the adjacent solid's global -k grad(T) and its outward projection."""
    face_sides = sides[face.exterior_rows]
    vector_integral = np.zeros(3)
    outward = 0.
    for side in np.unique(face_sides):
        rows = face_sides == side
        cells = tet[owners[face.exterior_rows[rows]]]
        points = xyz[cells]
        points = points - points[:, :1]
        corners = TRIANGLES[side]
        p0, p1, p2 = (points[:, index] for index in corners)
        opposite = 6 - sum(corners)  # 0 + 1 + 2 + 3
        sign = np.sign(np.einsum("ij,ij->i", np.cross(p1-p0, p2-p0), p0-points[:, opposite]))
        for bary, _, cross, weight in surface_rule(xyz[face.tri[rows]], TRI_QUADRATURE):
            l = np.zeros(4)
            l[corners] = bary
            dn = shape_gradient(l)
            grad = dn @ np.linalg.inv(points.transpose(0,2,1) @ dn)
            flux = -k*np.einsum("ei,eij->ej", theta[cells], grad)
            vector_integral += weight*np.linalg.norm(cross, axis=1) @ flux
            outward += weight*np.sum(sign*np.einsum("ij,ij->i", flux, cross))
    return (vector_integral/face.area).tolist(), float(outward)


def solve(node_bytes, element_bytes, request):
    allowed = {"conductivity_W_mK", "faces", "average_face", "cad_volume_m3", "cad_relative_tolerance",
               "nodes_sha256", "elements_sha256", "provenance", "sigma_W_m2_K4"}
    require(not set(request)-allowed, "Unsupported solid thermal request fields")
    for key, data in (("nodes_sha256", node_bytes), ("elements_sha256", element_bytes)):
        if key in request:
            require(hashlib.sha256(data).hexdigest() == request[key].lower(), f"Input digest differs: {key}")
    k = number(request["conductivity_W_mK"], "conductivity_W_mK")
    tol = number(request.get("cad_relative_tolerance", 1e-6), "cad_relative_tolerance")
    require(k > 0 and tol >= 0, "Expected positive conductivity and nonnegative CAD tolerance")
    ids, xyz, tet, precision = read_tables(node_bytes, element_bytes)
    tri, owners, sides = exterior(tet, with_owners=True)
    faces = bind_faces(ids, xyz, tri, request["faces"], tol)
    require(request["average_face"] in faces, "Unknown face for area averaging")
    measured = faces[request["average_face"]]
    prescribed = [face for face in faces.values() if face.kind == "temperature"]
    films = [face for face in faces.values() if face.kind == "convection"]
    require(prescribed or films, "Prescribe a temperature or a positive convection boundary.")
    offset = (prescribed or films)[0].temperature
    memberships = np.zeros(len(ids), dtype=int)
    theta = np.zeros(len(ids))
    for face in prescribed:
        rise = face.temperature - offset
        shared = face.nodes[memberships[face.nodes] > 0]
        require(np.all(theta[shared] == rise), f"Conflicting prescribed temperatures on shared nodes of {face.name}.")
        theta[face.nodes] = rise
        memberships[face.nodes] += 1
    free = memberships == 0
    fixed = np.flatnonzero(~free)
    cond, volume, min_det = conduction(xyz, tet, k)
    if "cad_volume_m3" in request:
        cad = number(request["cad_volume_m3"], "cad_volume_m3")
        require(cad > 0 and abs(volume-cad) <= tol*cad, "Mesh volume differs from CAD")

    system = cond
    rhs = np.zeros(len(ids))
    for f in films:
        system = system + local_matrix(f.tri, f.h*f.mass, len(ids))
        np.add.at(rhs, f.tri, f.h*(f.temperature-offset)*f.weights)
    if free.any():
        rhs_free = rhs[free] - system[free][:, fixed] @ theta[fixed]
        theta[free] = spsolve(system[free][:, free], rhs_free)
    require(np.isfinite(theta).all(), "No finite temperature solution")
    sigma = number(request.get("sigma_W_m2_K4", float(Stefan_Boltzmann)), "sigma_W_m2_K4")
    require(sigma > 0, "Expected a positive Stefan-Boltzmann constant in SI")
    radiation = radiating_surface_quadrature(xyz, faces, sigma)
    residual = system @ theta - rhs
    if radiation is not None:
        theta, residual, powers, quad_K, convergence = solve_radiation(
            system, rhs, theta, fixed, np.flatnonzero(free), offset, radiation)
    temperature = offset + theta
    base_in = float(residual[fixed].sum())
    face_results = {}
    convection_out = fixed_film = 0.
    radiation_out = fixed_radiation = 0.
    for f in faces.values():
        delta = theta[f.tri]
        mean_rise = float(np.sum(f.weights*delta)/f.area)
        centered = delta - mean_rise
        variance = np.einsum("ei,eij,ej->", centered, f.mass, centered)/f.area
        flow = shared = 0.
        if f.kind == "convection":
            excess = delta + (offset - f.temperature)
            flow = float(f.h*np.sum(f.weights*excess))
            film_rows = f.h*np.einsum("eij,ej->ei", f.mass, excess)
            shared = float(film_rows[~free[f.tri]].sum())
            convection_out += flow
            fixed_film += shared
        surface_T = temperature[f.nodes]
        mean_flux, fourier_out = surface_fourier(xyz, tet, owners, sides, f, theta, k)
        face_results[f.name] = dict(type=f.kind, tri6_faces=len(f.tri), node_count=len(f.nodes), area_m2=f.area,
            area_mean_K=offset+mean_rise, node_mean_K=float(surface_T.mean()),
            node_min_K=float(surface_T.min()), node_max_K=float(surface_T.max()),
            area_standard_deviation_K=float(np.sqrt(max(0., variance))), convection_out_W=flow,
            convection_on_fixed_rows_W=shared, fourier_out_W=fourier_out, area_mean_flux_global_W_m2=mean_flux)
        if f.kind == "radiation_to_ambient":
            group = radiation.groups[f.name]
            net = float(powers[group].sum())
            coupled = radiation.coefficients[group]
            fixed_share = float((radiation.basis[group].T @ powers[group])[fixed].sum())
            radiation_out += net
            fixed_radiation += fixed_share
            face_results[f.name].update(ambient_K=f.temperature, emissivity=f.emissivity, view_factor=f.view_factor,
                emission_to_ambient_W=float(coupled @ quad_K[group]**4),
                absorption_from_ambient_W=float(coupled.sum()*f.temperature**4),
                radiation_net_out_W=net, radiation_on_fixed_rows_W=fixed_share)
        if f.kind == "temperature":
            unique = f.nodes[memberships[f.nodes] == 1]
            face_results[f.name].update(prescribed_temperature_K=f.temperature,
                exclusive_reaction_in_W=float(residual[unique].sum()), shared_prescribed_nodes=len(f.nodes)-len(unique))
    weights = np.zeros(len(ids))
    np.add.at(weights, measured.tri, measured.weights)
    result = dict(schema_version=1, method="independent isoparametric Tet10 steady conduction",
        node_count=len(ids), element_count=len(tet), volume_m3=volume,
        min_absolute_quadrature_detJ_m3=min_det, coordinate_precision=precision,
        average_face=measured.name, area_mean_temperature_K=face_results[measured.name]["area_mean_K"],
        conductivity_W_mK=k, faces=face_results, base_reaction_in_W=base_in,
        base_conduction_rows_W=float((cond @ theta)[fixed].sum()), film_on_fixed_rows_W=fixed_film,
        prescribed_reaction_in_W=base_in, shared_prescribed_reaction_in_W=float(residual[memberships > 1].sum()),
        convection_out_W=convection_out, radiation_net_out_W=radiation_out, radiation_on_fixed_rows_W=fixed_radiation,
        balance_in_minus_out_W=base_in-convection_out-radiation_out,
        max_free_residual_W=float(np.max(np.abs(residual[free]), initial=0.)))
    if radiation is not None:
        result["radiation_solver"] = dict(sigma_W_m2_K4=sigma, temperature_unit="K",
            quadrature_points_per_Tri6=36, **convergence)
    return result, ids, temperature, ids[measured.nodes], weights[measured.nodes]


PAIR_RULES = {
    1: ((1/3, 1/3, 1.),),
    3: ((2/3, 1/6, 1/3), (1/6, 2/3, 1/3), (1/6, 1/6, 1/3)),
    6: TRI_QUADRATURE,
}


@dataclass
class BlackSurface:
    points: np.ndarray
    normals: np.ndarray
    areas: np.ndarray
    kelvin: np.ndarray

    def facing_box(self, other):
        # A tangent half-space excluding every target quadrature point contributes zero.
        lo, hi = other.points.min(axis=0), other.points.max(axis=0)
        extent = (hi-lo)/2
        to_center = (lo-self.points) + extent
        upper = np.einsum("ij,ij->i", self.normals, to_center) + np.abs(self.normals) @ extent
        padding = 16*np.finfo(float).eps*(np.max(np.abs(to_center), axis=1) + np.sum(extent))
        keep = upper >= -padding
        return BlackSurface(self.points[keep], self.normals[keep], self.areas[keep], self.kelvin[keep])


def black_surface_samples(xyz, tri, opposite, temperature, rule):
    points = xyz[tri]
    p0, p1, p2 = points[:, 0], points[:, 1], points[:, 2]
    sign = np.sign(np.einsum("ij,ij->i", np.cross(p1-p0, p2-p0), p0-xyz[opposite]))
    require(np.all(sign != 0), "Degenerate Tet10 owner of radiating face")
    position, normal, area, kelvin = [], [], [], []
    for _, shape, cross, weight in surface_rule(points, rule):
        magnitude = np.linalg.norm(cross, axis=1)
        position.append(p0 + np.einsum("i,eij->ej", shape, points-p0[:, None]))
        normal.append(cross*(sign/magnitude)[:, None])
        area.append(weight*magnitude)
        kelvin.append(temperature[tri] @ shape)
    data = BlackSurface(np.vstack(position), np.vstack(normal), np.concatenate(area), np.concatenate(kelvin))
    require(np.isfinite(data.kelvin).all() and np.all(data.kelvin >= 0), "Invalid interpolated absolute temperature")
    return data


def integrate_black_pair(first, second, sigma):
    a, b = first.facing_box(second), second.facing_box(first)
    exchange_area = emitted_a = emitted_b = net_out_a = 0.
    # Integrate both directions over the same pairs without storing a dense view matrix.
    for i in range(0, len(a.areas), 64):
        ia = slice(i, i+64)
        for j in range(0, len(b.areas), 2048):
            ib = slice(j, j+2048)
            ray = b.points[ib][None, :, :] - a.points[ia][:, None, :]
            dist2 = np.einsum("ijk,ijk->ij", ray, ray)
            require(np.all(dist2 > 0), "Radiating surfaces have coincident quadrature points")
            da = np.maximum(0., np.einsum("ijk,ik->ij", ray, a.normals[ia]))
            db = np.maximum(0., -np.einsum("ijk,jk->ij", ray, b.normals[ib]))
            w = a.areas[ia, None]*b.areas[None, ib]*(da/dist2)*(db/dist2)/np.pi
            ta, tb = a.kelvin[ia, None], b.kelvin[None, ib]
            exchange_area += w.sum()
            emitted_a += sigma*np.sum(w*ta**4)
            emitted_b += sigma*np.sum(w*tb**4)
            net_out_a += sigma*np.sum(w*(ta-tb)*(ta+tb)*(ta*ta+tb*tb))
    require(np.isfinite([exchange_area, emitted_a, emitted_b, net_out_a]).all(), "Nonfinite radiation integral")
    return float(exchange_area), [float(emitted_a), float(emitted_b)], float(net_out_a)


def postprocess_black_pair(node_bytes, element_bytes, field_bytes, request):
    allowed = {"visibility", "surfaces", "points_per_face", "sigma_W_m2_K4", "provenance",
               "nodes_sha256", "elements_sha256", "temperature_sha256"}
    require(not set(request)-allowed and request["visibility"] == "unoccluded_convex_exteriors",
            "Expected two black exterior surface groups with verified unobstructed mutual visibility")
    for key, data in (("nodes_sha256", node_bytes), ("elements_sha256", element_bytes), ("temperature_sha256", field_bytes)):
        if key in request:
            require(hashlib.sha256(data).hexdigest() == request[key].lower(), f"Input digest differs: {key}")
    n = request["points_per_face"]
    require(type(n) is int and n in PAIR_RULES, "Select 1, 3, or 6 points per Tri6")
    sigma = number(request.get("sigma_W_m2_K4", float(Stefan_Boltzmann)), "sigma_W_m2_K4")
    require(sigma > 0, "Expected a positive Stefan-Boltzmann constant in SI")
    ids, xyz, tet, ordering = read_tables(node_bytes, element_bytes, curved_native=True)
    tri, owners, sides, labels = exterior_topology(tet)
    require(labels.max() == 1, "Expected two face-connected solids for the black pair")
    require(not np.intersect1d(tet[labels == 0], tet[labels == 1]).size,
            "The two radiating solids share mesh nodes")
    with io.BytesIO(field_bytes) as stream:
        require(stream.readline().decode("utf-8-sig").strip() in ("id,T_K", "id,temperature_K"),
                "Expected node ID and absolute temperature in K")
        field = np.loadtxt(stream, delimiter=",", ndmin=2)
    require(field.shape == (len(ids), 2) and np.isfinite(field).all(), "Incomplete or nonfinite temperature field")
    field = field[np.argsort(field[:, 0])]
    require(np.array_equal(field[:, 0], ids) and np.all(field[:, 1] >= 0), "Temperature IDs or Kelvin values differ")
    specs = request["surfaces"]
    require(isinstance(specs, list) and len(specs) == 2, "Expected two named CAD selections")
    samples, groups, components = [], {}, []
    xyz = xyz-xyz[0]
    for spec in specs:
        name = spec["id"]
        require(isinstance(name, str) and name and name not in groups and
                not set(spec)-{"id", "native_node_ids", "cad_area_m2"}, "Invalid black surface group")
        nodes, mask = select_exterior(ids, tri, spec)
        region = np.unique(labels[owners[mask]])
        require(len(region) == 1 and int(region[0]) not in components, "Each surface must belong to a different solid")
        components.append(int(region[0]))
        opposite = tet[owners[mask], 6 - TRIANGLES[sides[mask]].sum(axis=1)]
        surface = black_surface_samples(xyz, tri[mask], opposite, field[:, 1], PAIR_RULES[n])
        area = float(surface.areas.sum())
        groups[name] = dict(nodes=len(nodes), triangles=int(mask.sum()), quadrature_area_m2=area,
                            quadrature_temperature_range_K=[float(surface.kelvin.min()), float(surface.kelvin.max())])
        if "cad_area_m2" in spec:
            cad = number(spec["cad_area_m2"], "cad_area_m2")
            require(cad > 0, "Expected a positive CAD area")
            groups[name].update(cad_area_m2=cad, relative_area_difference=(area-cad)/cad)
        samples.append(surface)
    exchange, emitted, net = integrate_black_pair(*samples, sigma)
    for i, row in enumerate(groups.values()):
        row.update(emitted_to_other_W=emitted[i], received_from_other_W=emitted[1-i],
                   net_out_W=net if i == 0 else -net, view_factor=exchange/row["quadrature_area_m2"])
        if "cad_area_m2" in row:
            row["view_factor_using_cad_area"] = exchange/row["cad_area_m2"]
    return dict(method="diffuse black surface exchange on a supplied nodal temperature field",
                visibility=request["visibility"], points_per_Tri6=n, sigma_W_m2_K4=sigma,
                exchange_area_m2=exchange, surfaces=groups, midside_binding=ordering)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("nodes", "elements", "request"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--fields", type=Path, help="CSV of all nodal absolute temperatures")
    parser.add_argument("--weights", type=Path, help="CSV of signed integral(N_i) and normalized weights on the complete measured face")
    parser.add_argument("--black-pair-field", type=Path, help="Postprocess two unobstructed black exterior groups on a supplied Kelvin field")
    args = parser.parse_args()
    sources = (args.nodes, args.elements, args.request)
    if args.black_pair_field:
        require(not args.fields and not args.weights, "Pair postprocessing uses the supplied temperature field")
        sources += (args.black_pair_field,)
    outputs = [p.resolve() for p in (args.output, args.fields, args.weights) if p is not None]
    require(len(set(outputs)) == len(outputs) and not set(outputs).intersection(p.resolve() for p in sources), "Output paths must be distinct from inputs and each other")
    data = [p.read_bytes() for p in sources]
    node_bytes, element_bytes, request_bytes = data[:3]
    request = json.loads(request_bytes)
    if args.black_pair_field:
        result = postprocess_black_pair(node_bytes, element_bytes, data[3], request)
    else:
        result, ids, field, face_ids, weights = solve(node_bytes, element_bytes, request)
    result["input_sha256"] = {key: hashlib.sha256(blob).hexdigest() for key, blob in
                              zip(("nodes", "elements", "request", "temperature"), data)}
    if args.fields:
        stream = io.StringIO()
        np.savetxt(stream, np.column_stack((ids, field)), delimiter=",", fmt=["%d", "%.17g"],
                   header="id,temperature_K", comments="")
        temperature_bytes = stream.getvalue().encode("ascii")
        args.fields.write_bytes(temperature_bytes)
        result["output_sha256"] = {"temperature": hashlib.sha256(temperature_bytes).hexdigest()}
    if args.weights:
        np.savetxt(args.weights, np.column_stack((face_ids, weights, weights/weights.sum())), delimiter=",",
                   fmt=["%d", "%.17g", "%.17g"], header="id,integral_N_m2,mean_weight", comments="")
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
