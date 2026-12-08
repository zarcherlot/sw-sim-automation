"""Advance one homogeneous Tri3 thermal shell or Tet4 solid with a constant convection boundary."""
import argparse
import hashlib
import json
import math
from itertools import combinations
from pathlib import Path

import numpy as np
from scipy import sparse
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import splu

from cylindrical_displacement import mesh_ids, sorted_vectors, table
from solid_buckling import locate_ids, require
from steady_shell_thermal import load_mesh as load_planar_mesh
from steady_solid_thermal import local_matrix, number


SCHEMES = {"backward_euler": 1., "crank_nicolson": .5}


def read_mesh(node_bytes, element_bytes, req):
    header = element_bytes.partition(b"\n")[0].decode("utf-8-sig").strip()
    if header == "id,n1,n2,n3":
        require("thickness_m" in req, "Tri3 needs the verified shell thickness in metres")
        thickness = number(req["thickness_m"], "thickness_m")
        tolerance = number(req.get("plane_tolerance_m", 1e-9), "plane_tolerance_m")
        require(thickness > 0 and tolerance > 0, "Shell thickness and plane tolerance must be positive")
        mesh = load_planar_mesh(node_bytes, element_bytes, tolerance)
        order = np.argsort(mesh.ids)
        ids = mesh.ids[order]
        cells = locate_ids(ids, mesh.ids[mesh.nodes])
        return ids, mesh.xy[order], cells, thickness

    require(header == "id,n1,n2,n3,n4", "Expected a canonical Tri3 or Tet4 connectivity table")
    require("thickness_m" not in req and "plane_tolerance_m" not in req, "Tet4 uses the actual 3-D nodal coordinates")
    ids, xyz = sorted_vectors(table(node_bytes, "id,x_m,y_m,z_m"))
    require(len(np.unique(xyz, axis=0)) == len(ids), "Coincident nodes need a separately verified interface")
    rows = mesh_ids(table(element_bytes, header))
    require(len(np.unique(rows[:, 0])) == len(rows), "Duplicate element ID")
    cells = locate_ids(ids, rows[:, 1:])
    require(np.unique(cells).size == len(ids), "Unused thermal nodes")
    return ids, xyz, cells, 1.


def boundary_facets(cells):
    """Return canonical exterior node tuples and reject disconnected/nonmanifold domains."""
    slots = cells.shape[1]
    require(len(np.unique(np.sort(cells, axis=1), axis=0)) == len(cells), "Duplicate element")
    sides = list(combinations(range(slots), slots - 1))
    all_sides = np.sort(cells[:, sides].reshape(-1, slots - 1), axis=1)
    faces, first, inverse, counts = np.unique(all_sides, axis=0, return_index=True, return_inverse=True, return_counts=True)
    require(counts.max() <= 2, "Nonmanifold exterior topology")
    first_for_row = first[inverse.ravel()]
    other = np.flatnonzero(np.arange(len(all_sides)) != first_for_row)
    adjacent = sparse.coo_matrix((np.ones(len(other)), (other // slots, first_for_row[other] // slots)),
                                 shape=(len(cells), len(cells)))
    require(connected_components(adjacent, directed=False, return_labels=False) == 1, "Expected one facet-connected domain")
    return faces[counts == 1]


def consistent_matrix(conn, integral, size):
    # On a linear simplex with n nodes, integral(N_i*N_j) has diagonal to off-diagonal ratio 2:1.
    n = conn.shape[1]
    blocks = integral[:, None, None] * (1 + np.eye(n)) / (n * (n + 1))
    return local_matrix(conn, blocks, size)


def assemble(ids, coords, cells, thickness, req):
    dim = coords.shape[1]
    k = number(req["conductivity_W_mK"], "conductivity_W_mK")
    rho = number(req["density_kg_m3"], "density_kg_m3")
    cp = number(req["specific_heat_J_kgK"], "specific_heat_J_kgK")
    h = number(req["h_W_m2K"], "h_W_m2K")
    require(min(k, rho, cp) > 0 and h >= 0, "Expected positive material constants and a nonnegative film coefficient")
    edges = coords[cells[:, 1:]] - coords[cells[:, :1]]
    determinant = np.abs(np.linalg.det(edges))
    require(np.all(np.isfinite(determinant) & (determinant > 0)), "Degenerate simplex")
    volume = determinant * (thickness / math.factorial(dim))
    grad = np.linalg.inv(edges).transpose(0, 2, 1)
    grad = np.concatenate((-grad.sum(axis=1, keepdims=True), grad), axis=1)
    stiffness = local_matrix(cells, (k * volume)[:, None, None] * (grad @ grad.transpose(0, 2, 1)), len(ids))
    capacity = consistent_matrix(cells, rho * cp * volume, len(ids))

    exterior = boundary_facets(cells)
    raw = np.asarray(req["film_facets"])
    require(raw.ndim == 2 and raw.shape[1] == dim and len(raw) > 0 and np.issubdtype(raw.dtype, np.integer),
            "film_facets must contain full edges (Tri3) or triangular faces (Tet4), using native integer node IDs")
    film_facets = np.sort(locate_ids(ids, raw), axis=1)
    require(len(np.unique(film_facets, axis=0)) == len(film_facets), "Repeated convection facet")
    boundary = set(map(tuple, exterior))
    require(all(tuple(f) in boundary for f in film_facets), "Convection selection includes a non-exterior facet")
    vertices = coords[film_facets]
    if dim == 2:
        area = thickness * np.linalg.norm(vertices[:, 1] - vertices[:, 0], axis=1)
    else:
        area = .5 * np.linalg.norm(np.cross(vertices[:, 1]-vertices[:, 0], vertices[:, 2]-vertices[:, 0]), axis=1)
    film = consistent_matrix(film_facets, h * area, len(ids))
    geometry = {"element_type": "Tri3" if dim == 2 else "Tet4", "nodes": len(ids), "elements": len(cells),
                "material_volume_m3": float(volume.sum()), "film_area_m2": float(area.sum()),
                "film_facets": len(film_facets), "adiabatic_exterior_facets": len(exterior)-len(film_facets)}
    return capacity, stiffness, film, geometry


def read_probe(payload, ids, *, quadratic=False):
    header = payload.partition(b"\n")[0].decode("utf-8-sig").strip()
    require(header in ("native_node_id,normalized_weight", "native_node_id,normalized_weight,half_quadrature_weight"),
            "Expected verified normalized nodal probe weights")
    rows = table(payload, header)
    order = np.argsort(ids)
    nodes = order[locate_ids(ids[order], mesh_ids(rows[:, 0]))]
    weights = rows[:, 1]
    require(np.unique(nodes).size == len(nodes) and abs(weights.sum()-1) < 1e-10,
            "Probe weights must be unique by node and sum to one")
    require(quadratic or np.all(weights >= 0), "Probe weights for a linear simplex must be nonnegative")
    result = np.zeros(len(ids))
    result[nodes] = weights
    return result


def constrained_factor(matrix, free, fixed, prescribed):
    rows = matrix.tocsr()[free]
    coupling = rows[:, fixed]
    known = coupling @ prescribed
    if not len(free):
        return lambda rhs, values=None: np.empty(0)
    lu = splu(rows[:, free].tocsc(), permc_spec="MMD_AT_PLUS_A", options={"SymmetricMode": True})
    return lambda rhs, values=None: lu.solve(rhs - (known if values is None else coupling @ values))


def theta_advance(mass, heat, dt, theta, free, fixed, prescribed):
    """Factor one time increment. The optional nodal supply is the interval load in W."""
    solve_free = constrained_factor(mass + theta*dt*heat, free, fixed, prescribed)
    rhs = (mass - (1-theta)*dt*heat).tocsr()[free]

    def advance(u, supply=None, endpoint_prescribed=None):
        load = rhs @ u
        if supply is not None:
            load += dt*supply[free]
        new = np.empty_like(u)
        new[fixed] = prescribed if endpoint_prescribed is None else endpoint_prescribed
        new[free] = solve_free(load, endpoint_prescribed)
        return new, (1-theta)*u + theta*new, (new-u) / dt

    return advance


def implicit_steps(mass, heat, dt, steps, scheme, initial, fixed=(), prescribed=()):
    """Solve M du/dt + K u = 0 on free rows. Keep the full initial field at t=0−."""
    fixed = np.asarray(fixed, dtype=int)
    prescribed = np.asarray(prescribed, dtype=float)
    free = np.setdiff1d(np.arange(len(initial)), fixed)
    theta = 1. if scheme == "bdf2" else SCHEMES[scheme]
    start = theta_advance(mass, heat, dt, theta, free, fixed, prescribed)
    later = None
    if scheme == "bdf2" and steps > 1:
        unit_mass = mass.tocsr()[free]
        later = constrained_factor(1.5*mass + dt*heat, free, fixed, prescribed)
    u = initial
    older = None
    for step in range(1, steps+1):
        if later is not None and step > 1:
            new = np.empty_like(u)
            new[fixed] = prescribed
            new[free] = later(unit_mass @ (2*u - .5*older))
            rate = (1.5*new - 2*u + .5*older) / dt
            evaluation = new
        else:
            new, evaluation, rate = start(u)
        yield step, new, evaluation, rate
        older, u = u, new


def solve(node_bytes, element_bytes, req, probe_bytes=None):
    """Use uniform initial temperature, constant Robin data and adiabatic remaining boundaries."""
    required = {"conductivity_W_mK", "density_kg_m3", "specific_heat_J_kgK", "h_W_m2K", "film_facets",
                "initial_C", "ambient_C", "scheme", "step_s", "steps"}
    require(isinstance(req, dict) and required <= req.keys() <= required | {"thickness_m", "plane_tolerance_m"},
            "Incomplete request or unsupported thermal condition")
    dt = number(req["step_s"], "step_s")
    steps = req["steps"]
    require(type(steps) is int and steps > 0 and dt > 0 and req["scheme"] in SCHEMES, "Invalid time discretization")
    initial = number(req["initial_C"], "initial_C")
    ambient = number(req["ambient_C"], "ambient_C")
    ids, coords, cells, thickness = read_mesh(node_bytes, element_bytes, req)
    mass, stiffness, robin, geometry = assemble(ids, coords, cells, thickness, req)
    probe = None if probe_bytes is None else read_probe(probe_bytes, ids)

    heat = stiffness + robin
    one = np.ones(len(ids))
    storage = mass @ one
    film = robin @ one
    u0 = initial - ambient
    u = u0 * one
    cumulative = 0.
    max_balance = max_step_balance = max_residual = 0.
    history = []

    def record(time, field, storage_change, balance):
        row = {"time_s": time, "volume_mean_C": ambient + float(storage @ field / storage.sum()),
               "convection_out_W": float(film @ field), "storage_change_J": storage_change,
               "integrated_convection_out_J": cumulative, "energy_balance_J": balance}
        if probe is not None:
            row["probe_C"] = ambient + float(probe @ field)
        history.append(row)

    record(0., u, 0., 0.)
    for step, new, evaluation, rate in implicit_steps(mass, heat, dt, steps, req["scheme"], u):
        outflow = float(film @ evaluation)
        cumulative += dt * outflow
        storage_change = float(storage @ (new-u0))
        balance = storage_change + cumulative
        max_balance = max(max_balance, abs(balance))
        max_step_balance = max(max_step_balance, abs(float(storage @ rate) + outflow))
        max_residual = max(max_residual, float(np.max(abs(mass @ rate + heat @ evaluation))))
        record(step*dt, new, storage_change, balance)
        u = new

    result = {"source": "independent transient P1 finite-element solution", "geometry": geometry, "scheme": req["scheme"],
              "step_s": dt, "steps": steps, "heat_capacity_J_K": float(storage.sum()), "film_conductance_W_K": float(film.sum()),
              "max_cumulative_energy_imbalance_J": max_balance, "max_step_energy_imbalance_W": max_step_balance,
              "max_nodal_residual_W": max_residual, "history": history}
    return result, ids, u + ambient


def main(solver=solve):
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("nodes", "elements", "request"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--probe-weights", type=Path, help="Normalized nodal weights on this exact mesh")
    parser.add_argument("--fields", type=Path, help="Write all native IDs and endpoint temperatures in Celsius")
    args = parser.parse_args()
    inputs = {"nodes": args.nodes, "elements": args.elements, "request": args.request}
    if args.probe_weights:
        inputs["probe_weights"] = args.probe_weights
    outputs = [p.resolve() for p in (args.output, args.fields) if p is not None]
    require(len(set(outputs)) == len(outputs) and not set(outputs).intersection(p.resolve() for p in inputs.values()),
            "Outputs must be distinct from the inputs and each other")
    data = {k: path.read_bytes() for k, path in inputs.items()}
    result, ids, temperature = solver(data["nodes"], data["elements"], json.loads(data["request"]), data.get("probe_weights"))
    result["input_sha256"] = {k: hashlib.sha256(payload).hexdigest() for k, payload in data.items()}
    if args.fields:
        np.savetxt(args.fields, np.column_stack((ids, temperature)), delimiter=",", fmt=["%d", "%.17g"],
                   header="id,temperature_C", comments="")
        result["fields_sha256"] = hashlib.sha256(args.fields.read_bytes()).hexdigest()
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
