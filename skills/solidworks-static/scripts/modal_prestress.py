"""Recompute small-displacement initial-stress modes on an authenticated SOLIDWORKS Tet10 mesh."""

import argparse
from dataclasses import dataclass
from itertools import product
import math
from pathlib import Path

import numpy as np
from scipy import sparse
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import LinearOperator, eigsh, splu

from ccx_static_evidence import FORCE_TO_N, c3d10_boundary_facets, face_facets
from modal_ccx import axis_of, digest, fixture_dofs, load_mesh, ordered_elements, read, require, section, write
from solid_buckling import (
    EDGES, assemble, locate_ids, material_matrix, order_straight_tet10, shape_gradient, strain_matrix,
)


@dataclass
class SolidModel:
    ids: np.ndarray
    xyz: np.ndarray
    element_ids: np.ndarray
    c3d10: np.ndarray
    tet: np.ndarray
    volume: np.ndarray
    fixed: np.ndarray
    load: np.ndarray
    E: float
    nu: float
    density: float
    provenance: dict
    selections: dict


def pinned(native, file, expected):
    path = native / file
    require(path.resolve().is_relative_to(native.resolve()) and digest(path) == expected.lower(),
            f"Modal archive fingerprint differs: {file}.")
    return read(path) if path.suffix == ".json" else None


def archive_definition(native, receipt_sha256, definition_sha256=None):
    receipt = pinned(native, "modal-run.json", receipt_sha256)
    proof = receipt.get("solid_prestress")
    if proof:
        live = pinned(native, "definition.json", proof["live_definition_sha256"])
        closed = "definition-reopened-solid.json"
        expected = proof["reopened_definition_sha256"]
        for side in ("live", "reopened"):
            pinned(native, f"mesh-{side}/elements-native.csv", proof[f"full_{side}_elements_sha256"])
        scopes = {"native_results_present": proof["native_results_present"],
                  "full_reopened_elements_sha256": proof["full_reopened_elements_sha256"]}
    else:
        require(bool(definition_sha256), "An older reopened archive needs an independently pinned definition digest.")
        live = None
        closed = "definition-reopened.json"
        expected = definition_sha256
        scopes = {"native_results_present": receipt.get("results_present"), "cwr_role": receipt.get("cwr_role")}
    require(definition_sha256 is None or expected.lower() == definition_sha256.lower(), "Definition pins disagree.")
    payload = pinned(native, closed, expected)
    definition = payload.get("definition", payload)
    if live is not None:
        for name in ("study", "configuration", "analysis_type", "mesh_type", "mesh_quality",
                     "materials", "options", "boundaries"):
            require(definition[name] == live[name], f"Live and reopened {name} differ.")
    require(definition["study"] == receipt["study"] and definition["configuration"] == receipt["configuration"] and
            (definition["analysis_type"], definition["mesh_type"], definition["mesh_quality"]) == (1, 0, 1),
            "Expected the reopened high-quality solid frequency study.")
    opts = definition["options"]
    require(opts["UseSoftSpring2"] is False and opts["ThermalResults"] == 0,
            "Soft springs and imported thermal loads are beyond this transfer.")
    return definition, {
        "study": receipt["study"], "configuration": receipt["configuration"], "mesh_scale": receipt["mesh_scale"],
        "receipt_sha256": receipt_sha256.lower(), "definition_file": closed, "definition_sha256": expected.lower(),
        "model_sha256": receipt["model_sha256"], "cwr_sha256": receipt["cwr_sha256"],
        "mesh_table_hashes": receipt["reopened"], **scopes,
    }


def exterior_edges(facets):
    edges = {}
    for a, b, c, ab, bc, ca in facets:
        for i, j, mid in ((a, b, ab), (b, c, bc), (c, a, ca)):
            key = min(i, j), max(i, j)
            require(edges.setdefault(key, mid) == mid, "Nonconforming exterior Tet10 edge.")
    return edges


def straight_edge(selection, xyz, edges, tolerance):
    require(selection.get("circle") is None, "Expected a straight CAD edge.")
    ends = np.asarray(selection["ends_m"], dtype=float)
    require(ends.shape == (2, 3) and np.isfinite(ends).all(), "Invalid CAD edge endpoints.")
    start, end = ends
    length = np.linalg.norm(end - start)
    require(length > tolerance and math.isclose(length, selection["length_m"], rel_tol=2e-6),
            "CAD edge length differs from its straight endpoint distance.")
    axis = (end - start) / length
    on_edge = set()
    stations = {}
    for i, x in xyz.items():
        offset = x - start
        z = offset @ axis
        if -tolerance <= z <= length + tolerance and np.linalg.norm(offset - z*axis) <= tolerance:
            on_edge.add(i)
            stations[i] = z
    matching = [(i, j, k) for (i, j), k in edges.items() if {i, j, k} <= on_edge]
    nodes = {i for edge in matching for i in edge}
    spans = sorted(tuple(sorted((stations[i], stations[j]))) for i, j, _ in matching)
    require(spans and abs(spans[0][0]) <= tolerance and abs(spans[-1][1]-length) <= tolerance and
            all(abs(a[1]-b[0]) <= tolerance for a, b in zip(spans, spans[1:])),
            "Exterior quadratic segments do not cover the CAD edge once end to end.")
    return nodes, {"length_m": length, "segments": len(spans)}


def planar_face(selection, xyz, exterior, tolerance):
    require(selection.get("surface") == "plane", "Expected a planar CAD face.")
    normal = selection["normal"]
    axis = axis_of(normal)-1
    bounds = np.reshape(selection["box_m"], (2, 3)) * 1000
    require(np.isfinite(bounds).all() and (bounds[1] >= bounds[0]).all() and
            bounds[1, axis] - bounds[0, axis] <= tolerance*1000, "Missing axis-aligned CAD face bounds.")
    cad = {"type": "plane", "centroid_mm": bounds.mean(axis=0), "outward_normal": normal,
           "bbox_mm": bounds.ravel(), "area_mm2": selection["area_m2"]*1e6, "face_index": selection.get("feature", "")}
    return face_facets(exterior, xyz, cad, tolerance*1000)


def signed_force(boundary):
    p = boundary["parameters"]
    factors = {"swsForceUnitNOrNm": 1., "swsForceUnitlbOrlbin": FORCE_TO_N["lbf"]}
    require(p["kind"] == "force" and p["force_type"] == "swsForceTypeForceOrMoment" and
            p["unit"] in factors and p["nonuniform"] is False and not any(p["moments_enabled"]),
            f"Expected a uniform component total face force in N or lbf for {boundary['Name']}.")
    transform = (boundary.get("reference") or {}).get("plane_transform")
    require(transform is not None and len(transform) >= 13, "Force requires a Cartesian reference plane.")
    basis = np.array(transform[:9], dtype=float).reshape(3, 3)
    require(np.allclose(basis @ basis.T, np.eye(3), rtol=0, atol=1e-9), "Force frame is not orthonormal.")
    active = np.asarray(p["components_enabled"], dtype=bool)
    components = np.asarray(p["components"], dtype=float)
    require(active.shape == components.shape == (3,) and active.any() and np.isfinite(components).all(),
            "Invalid force components.")
    force = (components*active) @ basis * factors[p["unit"]]
    require(np.linalg.norm(force) > 0, "Saved active force is zero.")
    return force


def transfer(definition, xyz, items, tolerance):
    facets = c3d10_boundary_facets(conn for _, conn in items)
    edges = exterior_edges(facets)
    points_mm = {i: p*1000 for i, p in xyz.items()}
    ids = sorted(xyz)
    index = {node: i for i, node in enumerate(ids)}
    restraints, evidence = [], {"fixtures": [], "forces": []}
    loads = np.zeros((len(ids), 3))
    for boundary in definition["boundaries"]:
        if boundary["State"] != 0:
            continue
        name, kind, selections = boundary["Name"], boundary["Type"], boundary["selected"]
        require(kind in (2, 3) and boundary.get("detail_error") is None and selections,
                f"Unsupported boundary or missing readback for {name}.")
        is_force = kind == 3
        require(not is_force or len(selections) == 1, "Use one selected planar face per saved total force.")
        for item in selections:
            geom = item["geometry"]
            face = geom["kind"] == "face"
            require(face or (not is_force and geom["kind"] == "edge"), f"Unsupported selected geometry for {name}.")
            if face:
                tris, areas, corners, mids, details = planar_face(geom, points_mm, facets, tolerance)
                nodes = corners | mids
                require(abs(details["area_relative_difference"]) <= 2e-6,
                        f"Exterior Tet10 facets do not match CAD area for {name}.")
            else:
                nodes, details = straight_edge(geom, xyz, edges, tolerance)
            native = item.get("nodes")
            require(native is not None and item.get("node_error") is None and nodes == set(native),
                    f"Reopened native node set differs from CAD mesh selections for {name}.")
            details = {"name": name, "geometry": geom["kind"], "native_nodes": sorted(nodes), **details}
            if is_force:
                # Coincident forces superpose. Triangles contribute area/3 at their three quadratic edge nodes.
                force = signed_force(boundary)
                weights, centroid = np.zeros(len(ids)), np.zeros(3)
                for tri, area in zip(tris, areas, strict=True):
                    weights[[index[n] for n in tri[3:]]] += area/3
                    centroid += area*np.mean([xyz[n] for n in tri[:3]], axis=0)
                total = math.fsum(areas)
                nodal = weights[:, None]/total * force
                loads += nodal
                moment = np.cross(np.array([xyz[n] for n in ids]), nodal).sum(axis=0)
                require(np.allclose(moment, np.cross(centroid/total, force), rtol=2e-7,
                                    atol=np.linalg.norm(force)*tolerance), "Nodal face load moment differs.")
                evidence["forces"].append({**details, "resultant_N": force.tolist(),
                                           "moment_N_m_about_origin": moment.tolist(),
                                           "centroid_m": (centroid/total).tolist()})
            else:
                evidence["fixtures"].append(details)
        if not is_force:
            p = boundary["parameters"]
            require(p["restraint_type"] in {"swsRestraintTypeFixed", "swsRestraintTypeImmovable",
                                            "swsRestraintTypeReferenceGeometry", "swsRestraintTypeFlatFace",
                                            "swsRestraintTypeSymmetric"} and not any(p["rotation_enabled"]),
                    f"Unsupported solid fixture type for {name}.")
            if p["restraint_type"] == "swsRestraintTypeReferenceGeometry":
                require(p["coordinate_type"] == 1 and
                        (boundary.get("reference") or {}).get("plane_transform") is not None,
                        f"Missing Cartesian fixture frame for {name}.")
            restraints.append(boundary)

    dofs, local, _ = fixture_dofs({"boundaries": restraints}, xyz, {})
    require(not local and bool(dofs), "Global Cartesian solid supports are required.")
    fixed = np.zeros_like(loads, dtype=bool)
    for node, components in dofs.items():
        fixed[index[node], [d - 1 for d in components if d <= 3]] = True
    evidence["fixed_dofs"] = {str(node): [d for d in sorted(components) if d <= 3] for node, components in dofs.items()}
    positions = np.array([xyz[node] for node in ids])
    relative = positions - np.mean(positions, axis=0)
    rigid = np.concatenate((np.broadcast_to(np.eye(3), (len(ids), 3, 3)),
                            np.cross(np.eye(3)[None, :, :], relative[:, None, :]).swapaxes(1, 2)), axis=2)
    rank = int(np.linalg.matrix_rank(rigid[fixed]))
    require(rank == 6, "A rigid-body motion remains in the transferred solid fixture.")
    evidence["rigid_constraint_rank"] = rank
    return fixed, loads, evidence


def prepare(native, receipt_sha256, definition_sha256=None, tolerance=3e-7):
    require(math.isfinite(tolerance) and tolerance > 0, "Expected a positive geometry tolerance in metres.")
    definition, provenance = archive_definition(native, receipt_sha256, definition_sha256)
    require(len(definition["solid_geometry"]) == 1 and len(definition["materials"]) == 1,
            "Only one continuous homogeneous solid is supported.")
    E, nu, density, _ = section(definition, "solid")
    require(all(map(math.isfinite, (E, nu, density))), "Nonfinite solid material.")
    xyz, raw = load_mesh(native)
    require(all(len(row) == 11 for row in raw), "Expected only ten-node tetrahedra.")
    ids = np.array(sorted(xyz), dtype=np.int32)
    positions = np.array([xyz[node] for node in ids])
    items = ordered_elements(xyz, raw, "solid", True)
    c3d10 = locate_ids(ids, np.asarray([nodes for _, nodes in items], dtype=np.int32))
    require(np.unique(c3d10).size == len(ids), "Mesh contains unused nodes.")
    neighbours = c3d10[:, 1:].ravel()
    adjacency = sparse.coo_matrix((np.ones(len(neighbours), dtype=bool),
                                  (np.repeat(c3d10[:, 0], 9), neighbours)), shape=(len(ids), len(ids))).tocsr()
    require(connected_components(adjacency, directed=False, return_labels=False) == 1,
            "The transferred solid mesh is disconnected.")
    tet = c3d10.copy()
    precision = order_straight_tet10(positions*1000, tet)
    ccx_order = ((0, 1), (1, 2), (0, 2), (0, 3), (1, 3), (2, 3))
    require(np.array_equal(c3d10, tet[:, [0, 1, 2, 3] + [4+EDGES.index(edge) for edge in ccx_order]]),
            "Independent Tet10 midside maps differ.")
    vertices = positions[tet[:, :4]]
    determinant = np.linalg.det((vertices[:, 1:] - vertices[:, :1]).transpose(0, 2, 1))
    volume = determinant/6
    solid, = definition["solid_geometry"]
    require(np.all(volume > 0) and math.isclose(volume.sum(), solid["volume_m3"], rel_tol=2e-6) and
            np.allclose([positions.min(axis=0), positions.max(axis=0)], np.reshape(solid["box_m"], (2, 3)),
                        rtol=0, atol=tolerance), "Tet10 mesh does not cover the CAD solid dimensions and volume.")
    fixed, loads, evidence = transfer(definition, xyz, items, tolerance)
    provenance.update(coordinate_precision=precision, geometry_tolerance_m=tolerance)
    return SolidModel(ids, positions, np.asarray([eid for eid, _ in items]), c3d10, tet, volume,
                      fixed, loads, E, nu, density, provenance, evidence)


def consistent_mass(model):
    coordinates, weights = np.polynomial.legendre.leggauss(4)
    examples = tuple(zip((coordinates+1)/2, weights/2))
    reference = np.zeros((10, 10))
    for (a, wa), (b, wb), (c, wc) in product(examples, repeat=3):
        L = np.array([(1-a)*(1-b)*(1-c), a, (1-a)*b, (1-a)*(1-b)*c])
        N = np.r_[L*(2*L-1), [4*L[i]*L[j] for i, j in EDGES]]
        reference += 6*wa*wb*wc*(1-a)**2*(1-b)*np.outer(N, N)
    tet, n = model.tet, len(model.ids)
    values = model.density * model.volume[:, None, None] * reference[None, :, :]
    scalar = sparse.coo_matrix((values.ravel(), (np.repeat(tet, 10, axis=1).ravel(),
                               np.tile(tet, (1, 10)).ravel())), shape=(n, n)).tocsr()
    M = sparse.kron(scalar, sparse.eye(3), format="csr")
    return M, float(scalar.sum())


def positive_factor(matrix):
    lu = splu(matrix.tocsc(), permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0,
              options={"Equil": False, "SymmetricMode": True})
    diagonal = lu.U.diagonal()
    mismatch = lu.U - sparse.diags(diagonal) @ lu.L.T
    maximum = float(np.max(abs(mismatch.data), initial=0) / np.max(abs(lu.U.data)))
    require(np.array_equal(lu.perm_r, lu.perm_c) and np.min(diagonal) > 0 and maximum < 1e-10,
            "The reduced tangent did not pass a positive symmetric LDL verification.")
    return lu, {"minimum_positive_pivot": float(np.min(diagonal)), "relative_factor_error": maximum}


def eigensystem(K, M, count, lu):
    require(0 < count < K.shape[0], "Mode count must fit the free displacement system.")
    inverse = LinearOperator(K.shape, matvec=lu.solve, dtype=float)
    return eigsh(K, k=count, M=M, sigma=0., which="LM", OPinv=inverse, tol=1e-11,
                 v0=np.linspace(0.5, 1.5, K.shape[0]))


def eigen_residual(K, M, values, modes):
    lhs, rhs = K @ modes, (M @ modes)*values[None, :]
    return np.linalg.norm(lhs-rhs, axis=0)/(np.linalg.norm(lhs, axis=0)+np.linalg.norm(rhs, axis=0))


def spectrum(M, order, values, modes, residual):
    energies = M @ modes * modes
    components = np.vstack([energies[order % 3 == i].sum(axis=0) for i in range(3)])
    components /= components.sum(axis=0)
    return [{"global_mode": i+1, "eigenvalue_rad2_s2": float(v), "frequency_Hz": float(np.sqrt(v)/math.tau),
             "kinetic_energy_fraction_xyz": components[:, i].tolist(), "relative_eigen_residual": float(residual[i])}
            for i, v in enumerate(values)]


def balance(model, x, internal, tolerance):
    reaction = (internal-model.load)*model.fixed
    force = model.load.sum(axis=0)
    scale = math.fsum(np.linalg.norm(f["resultant_N"]) for f in model.selections["forces"])
    require(scale > 0, "A loaded analysis requires a nonzero force scale.")
    centre = x.mean(axis=0)
    residual = model.load + reaction
    force_rel = float(np.linalg.norm(residual.sum(axis=0))/scale)
    moment_rel = float(np.linalg.norm(np.cross(x-centre, residual).sum(axis=0)) /
                       (scale*np.linalg.norm(np.ptp(x, axis=0))))
    free_rel = float(np.linalg.norm((internal-model.load)[~model.fixed])/scale)
    require(max(force_rel, moment_rel, free_rel) <= tolerance, "Static force, moment or free-DOF residual failed.")
    return {"applied_N": force.tolist(), "support_reaction_N": reaction.sum(axis=0).tolist(),
            "force_residual_relative": force_rel, "moment_residual_relative": moment_rel,
            "free_dof_residual_relative": free_rel, "moment_origin_m": centre.tolist()}


def linear_initial_stress(model, count):
    x, tet = model.xyz, model.tet
    C = material_matrix(model.E, model.nu)
    K, _ = assemble(x, tet, C)
    M, mass = consistent_mass(model)
    require(math.isclose(mass, model.volume.sum()*model.density, rel_tol=2e-12), "Consistent mass check failed.")
    free = np.flatnonzero(~model.fixed.ravel())
    k, m = K[free][:, free], M[free][:, free]
    factor, proof = positive_factor(k)
    statics = None
    if model.selections["forces"]:
        u = np.zeros(x.size)
        u[free] = factor.solve(model.load.ravel()[free])
        statics = balance(model, x, (K @ u).reshape(-1, 3), tolerance=1e-7)
        vertices = x[tet[:, :4]]
        jac = np.linalg.inv((vertices[:, 1:]-vertices[:, :1]).transpose(0, 2, 1))
        B = strain_matrix(shape_gradient(np.full(4, .25)) @ jac)
        dofs = (3*tet[:, :, None]+np.arange(3)).reshape(-1, 30)
        mean_stress = np.average(np.einsum("nki,ni->nk", B, u[dofs]) @ C, axis=0, weights=model.volume)
        statics.update(volume_mean_stress_Pa=dict(zip(("Sxx", "Syy", "Szz", "Sxy", "Syz", "Szx"),
                                                     mean_stress.tolist())),
                       maximum_abs_displacement_m=abs(u.reshape(-1, 3)).max(axis=0).tolist())
        Kg, _ = assemble(x, tet, C, u)
        k = k + Kg[free][:, free]
        factor, proof = positive_factor(k)
    mu, vec = eigensystem(k, m, count, factor)
    residual = eigen_residual(k, m, mu, vec)
    require(np.all(mu > 0) and float(np.max(residual)) <= 1e-6, "Initial-stress eigenpair verification failed.")
    modes = np.zeros((x.size, count))
    modes[free] = vec
    return {"method": "small-displacement K+Kg and independent consistent mass", "mass_kg": mass,
            "positive_tangent": proof, "static": statics, "spectrum": spectrum(m, free, mu, vec, residual)}, modes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--receipt-sha256", required=True)
    parser.add_argument("--definition-sha256")
    parser.add_argument("--modes", type=int, default=8)
    parser.add_argument("--geometry-tolerance-m", type=float, default=3e-7)
    parser.add_argument("--ccx", type=Path)
    parser.add_argument("--ccx-sha256")
    args = parser.parse_args()
    require(bool(args.ccx) == bool(args.ccx_sha256), "Provide the CalculiX executable and its SHA-256 together.")
    model = prepare(args.native, args.receipt_sha256, args.definition_sha256, args.geometry_tolerance_m)
    args.output.mkdir()
    readback, modes = linear_initial_stress(model, args.modes)
    field = args.output/"initial-stress-modes.npz"
    np.savez_compressed(field, ids=model.ids, xyz_m=model.xyz, modes=modes)
    readback["mode_shapes_sha256"] = digest(field)
    report = {"schema_version": 1, "archive": model.provenance, "selection_and_load": model.selections,
              "E_Pa": model.E, "poisson": model.nu, "rho_kg_m3": model.density,
              "reference_mesh_volume_m3": float(model.volume.sum()), "initial_stress": readback}
    if args.ccx:
        from modal_ccx_prestress import solve_ccx
        report["ccx_perturbation"] = solve_ccx(model, args.output, args.ccx, args.ccx_sha256, args.modes)
    write(args.output/"prestress-modal.json", report)


if __name__ == "__main__":
    main()
