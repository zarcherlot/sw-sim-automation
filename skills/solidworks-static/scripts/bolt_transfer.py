"""Recover the signed loads of two rigid bolt connectors from a verified Tet10 displacement field."""
import argparse
import json
from pathlib import Path
import subprocess

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

import assembly_convergence as archive
import assembly_face_study as faces
import audit_tet10_jacobians as tet
from assembly_convergence import require


# Same distance as AssemblyBoltImprintToleranceM (m -> mm). No nearest-node matching.
RING_TOL_MM = 2e-5


def recover(x, cells, u, young_mpa, nu):
    """Internal nodal forces in N, using the physical (possibly curved) Tet10 map, mm and MPa."""
    require(x.shape == u.shape and x.ndim == 2 and x.shape[1] == 3
            and np.isfinite(x).all() and np.isfinite(u).all(), "Invalid coordinates or displacements")
    require(cells.ndim == 2 and cells.shape[1] == 10 and len(cells) and cells.dtype.kind in "iu"
            and cells.min() >= 0 and cells.max() < len(x)
            and np.all(np.diff(np.sort(cells, axis=1), axis=1) > 0)
            and np.unique(cells).size == len(x), "Invalid Tet10 connectivity or orphan nodes")
    require(archive._numeric(young_mpa) and young_mpa > 0 and archive._numeric(nu) and -1 < nu < .5,
            "Expected isotropic elasticity")
    mu = young_mpa/(2*(1+nu))
    lam = (2*mu*nu)/(1-2*nu)
    deriv = tet.gradients(np.vstack((tet.NODE_AND_CENTROID, tet.FOUR_POINT)))
    forces = np.zeros_like(x, dtype=float)
    minimum = np.inf
    for start in range(0, len(cells), 2048):
        tags = cells[start:start+2048]
        xyz = (x[tags]-x[tags[:, :1]]).transpose(0, 2, 1)
        disp = (u[tags]-u[tags[:, :1]]).transpose(0, 2, 1)
        # Measure orientation against the four corners. A reversed parameterization
        # is harmless, a sign change inside one element is not.
        ref = np.linalg.det(xyz[:, :, 1:4])
        require(np.all(ref != 0), "Degenerate corner tetrahedron")
        jac = xyz[:, None] @ deriv
        det = np.linalg.det(jac)
        ratio = det/ref[:, None]
        require(np.isfinite(ratio).all() and ratio.min() > 0, "Singular or folded Tet10 at a checked point")
        minimum = min(minimum, float(ratio.min()))
        grad = deriv[-4:] @ np.linalg.inv(jac[:, -4:])
        gu = disp[:, None] @ grad
        stress = mu*(gu+gu.swapaxes(-1, -2)) + lam*np.trace(gu, axis1=-2, axis2=-1)[..., None, None]*np.eye(3)
        # Each point carries 1/24 of the local Jacobian determinant.
        weights = abs(det[:, -4:])/24
        np.add.at(forces, tags, ((grad @ stress)*weights[..., None, None]).sum(axis=1))
    require(np.isfinite(forces).all(), "Nonfinite internal force")
    return forces, minimum


def _locate(ids, native):
    rows = np.searchsorted(ids, native)
    require(rows.size and rows.max() < len(ids) and np.array_equal(ids[rows], native),
            "Unknown mesh node")
    return rows


def _mesh(read, result):
    ids, x = archive._table(read("reopened/nodes.csv"), tet.NODES_HEADER)
    uid, u = archive._table(read("reopened/displacements.csv"), "id,ux_mm,uy_mm,uz_mm")
    _, conn = archive._table(read("reopened/tet10.csv"), tet.MESH_HEADER)
    require(len(ids) == result["nodes"] and len(conn) == result["elements"] and np.array_equal(ids, uid),
            "Inconsistent mesh and displacement tables")
    raw = _locate(ids, conn)
    cells, topology = tet.order_tets(x, raw)
    require(np.array_equal(raw, cells), "Unexpected native Tet10 order")
    require(len(np.unique(np.sort(cells[:, :4], axis=1), axis=0)) == len(cells), "Repeated tetrahedron")
    return ids, x, cells, u, topology


def _parts(cells, size):
    # Connect each first corner to the other nine nodes, never by coordinate proximity.
    a, b = cells[:, 0].repeat(9), cells[:, 1:].ravel()
    graph = coo_matrix((np.ones(len(a)), (a, b)), shape=(size, size))
    count, labels = connected_components(graph, directed=False)
    require(count == 2, "Expected exactly two disconnected solid meshes")
    return labels


def _annulus(end, ids, x, cells, component):
    """Recover the entire bearing footprint. The archived imprint is only its outer loop."""
    center = np.asarray(end["center_m"])*1000
    normal = np.asarray(end["normal"], dtype=float)
    require(center.shape == normal.shape == (3,) and abs(np.linalg.norm(normal)-1) < 1e-8,
            "Invalid bearing center or normal")
    inner, outer = (1000*end[k] for k in ("hole_radius_m", "bearing_radius_m"))
    require(inner > RING_TOL_MM and outer-inner > 2*RING_TOL_MM, "Ambiguous seat radii")
    delta = x-center
    radius = np.linalg.norm(delta, axis=1)
    planar = component & (abs(delta @ normal) <= RING_TOL_MM)
    hole = planar & (abs(radius-inner) <= RING_TOL_MM)
    imprint = planar & (abs(radius-outer) <= RING_TOL_MM)
    require(hole.sum() >= 6 and imprint.sum() >= 6
            and np.array_equal(ids[imprint], np.sort(end["node_ids"])), "Incomplete or misplaced bearing imprint")
    nodes = np.flatnonzero(planar & (radius >= inner-RING_TOL_MM) & (radius <= outer+RING_TOL_MM))
    tri, _, rim = faces._triangles(cells, nodes, x)
    a, b, c = x[tri].transpose(1, 0, 2)
    require(np.all(np.cross(b-a, c-a) @ normal > 0), "Bearing face has the wrong material side")
    require(np.array_equal(np.unique(rim), np.flatnonzero(hole | imprint))
            and (hole[rim[:, 0]] == hole[rim[:, 1]]).all(), "Expected separate bore and imprint loops")
    # Each boundary vertex already has degree two. Require a single wrap on each circle.
    for loop in (hole, imprint):
        s, t = delta[rim[loop[rim[:, 0]]]].transpose(1, 0, 2)
        angle = np.arctan2(abs(np.cross(s, t) @ normal), (s*t).sum(axis=1))
        require(angle.max() < np.pi and abs(angle.sum()-2*np.pi) <= 1e-6, "Incomplete annular boundary")
    # A larger node count need not refine the radial direction. Count the parent
    # triangles that still connect the bore directly to the outer imprint.
    corners = np.diagonal(tri.reshape(-1, 4, 3)[:, :3], axis1=1, axis2=2)
    unique = np.unique(corners)
    width = dict(tri6_count=len(corners), bore_corners=int(hole[unique].sum()),
                 imprint_corners=int(imprint[unique].sum()),
                 interior_corners=int((~(hole | imprint)[unique]).sum()),
                 spanning_tri6=int((hole[corners].any(axis=1) & imprint[corners].any(axis=1)).sum()))
    return nodes, np.flatnonzero(imprint), center, width


def _peak_support(ids, x, cells, stress, checks):
    """Keep all tied global nodes. A midside has one unique parent edge after _mesh()."""
    require(stress.shape == ids.shape and np.isfinite(stress).all() and stress.min() >= 0,
            "Invalid equivalent stress")
    counts = np.bincount(cells.ravel(), minlength=len(ids))
    occurrence = np.empty(len(ids), dtype=int)
    occurrence[cells.ravel()] = np.arange(cells.size)
    footprints = {n: key for key, row in checks.items() for n in row.get("node_ids", [])}
    points = []
    for index in np.flatnonzero(stress == stress.max()):
        node = int(ids[index])
        element, slot = divmod(occurrence[index], 10)
        point = dict(node=node, xyz_mm=x[index].tolist(), incident_tet10=int(counts[index]),
                     bearing=footprints.get(node), kind="corner" if slot < 4 else "midside")
        if slot >= 4:
            edge = np.sort(cells[element, list(tet.EDGES[slot-4])])
            a, b = x[edge]
            point.update(parent_node_ids=ids[edge].tolist(), parent_xyz_mm=x[edge].tolist(),
                         chord_mm=float(np.linalg.norm(a-b)),
                         offset_from_chord_midpoint_mm=float(np.linalg.norm(x[index]-(a+b)/2)))
        points.append(point)
    return dict(von_nodal_max_MPa=float(stress.max()), points=points)


def _load_weights(cells, nodes, x):
    """Integrate each Tri6 shape function on the complete planar face, retaining curved edges."""
    tri, area, _ = faces._triangles(cells, nodes, x)
    # Invert only the documented 1-to-4 subdivision of each real Tri6.
    a, b, c, mid = tri.reshape(-1, 4, 3).transpose(1, 0, 2)
    q = np.column_stack((a[:, 0], b[:, 1], c[:, 2], mid))
    require(np.array_equal(q[:, faces._SPLIT].reshape(-1, 3), tri), "Unknown face subdivision")
    p = x[q]-x[q[:, :1]]
    normal = np.cross(p[0, 1], p[0, 2]).astype(float)
    require(np.linalg.norm(normal) > 0, "Collapsed load triangle")
    normal /= np.linalg.norm(normal)
    require(abs((x[nodes]-x[nodes[0]]) @ normal).max() <= RING_TOL_MM, "Nonplanar load face")
    # Three Gauss points on each axis of the collapsed square integrate N_i det(J) exactly
    # for a regular planar Tri6 (degree 4 on the triangle).
    z, w = np.polynomial.legendre.leggauss(3)
    weights = np.zeros(len(x))
    for u, wu in zip((1+z)/2, w/2):
        for v, wv in zip((1+z)/2, w/2):
            a, b, c = (1-u)*(1-v), u, (1-u)*v
            shape = np.array([a*(2*a-1), b*(2*b-1), c*(2*c-1), 4*a*b, 4*b*c, 4*a*c])
            db = np.array([1-4*a, 4*b-1, 0, 4*(a-b), 4*c, -4*c])
            dc = np.array([1-4*a, 0, 4*c-1, -4*b, 4*b, 4*(a-c)])
            jac = np.cross(db @ p, dc @ p) @ normal
            require(jac.min() > 0, "Folded load face at a quadrature point")
            np.add.at(weights, q, jac[:, None]*shape*wu*wv*(1-u))
    return weights[nodes], float(area.sum())


def _material(definition, create, parts):
    settings = definition["settings"]
    require(not any(settings[k] for k in ("LargeDisplacement2", "UseSoftSpring2", "UseInertialRelief2",
                                         "UseInPlaneEffect2", "ThermalResults")), "Unsupported study settings")
    materials = definition["materials"]
    require(len(materials) == 2 and {m["instance"] for m in materials} == parts, "Expected one body per instance")
    young, nu = create["material"]["young_pa"], create["material"]["poisson"]
    for m in materials:
        mat = m["material"]
        props = mat["properties_SI"]
        require(mat["model_type"] == 0 and props["EX"]["value"] == young and props["NUXY"]["value"] == nu
                and not any(props[k]["temperature_curve"] for k in ("EX", "NUXY")),
                "Reopened isotropic material differs from the approved material")
    return young*1e-6, nu


def _groups(request, read, ids, labels):
    create = request["create"]
    pair = create["no_penetration_pair"]
    require(pair["friction_coefficient"] == 0 and not create["bonded_pairs"]
            and len(create["bolts"]) == 2 and len(create["fixed_faces"]) == 1 and len(create["face_forces"]) <= 1,
            "Expected two bolts, one frictionless pair, one fixed face and at most one face force")
    selectors = dict(support=create["fixed_faces"][0], source=pair["source"], target=pair["target"])
    if create["face_forces"]:
        selectors["load"] = create["face_forces"][0]["face"]
    groups = archive._json(read("reopened/face-node-groups.json"))["selection_node_sets"]
    used, components, rows = set(), {}, {}
    for role, selector in selectors.items():
        name = selector["component"]
        match = [item for item in request["face_groups"] if item["component"] == name
                 and item["face_id"] == selector["face_id"] and item["selection_source"] == "cad_face"]
        require(len(match) == 1, f"Need one approved face group for {role}")
        # Persist references of the saved copy can differ. Join on the verified selection identity.
        keys = ("component", "item", "selection_index", "selection_source")
        found = [g for g in groups if all(g[k] == match[0][k] for k in keys)]
        require(len(found) == 1, f"Ambiguous reopened {role} group")
        nodes = _locate(ids, found[0]["ids"])
        part = labels[nodes[0]]
        require(len(nodes) >= 6 and len(np.unique(nodes)) == len(nodes) and not used.intersection(nodes)
                and np.all(labels[nodes] == part) and components.setdefault(name, part) == part,
                "Overlapping, incomplete or mixed-instance face nodes")
        used.update(nodes)
        rows[role] = (found[0], nodes)
    require(len(components) == 2 and set(components) == set(request["component_instances"])
            and len(set(components.values())) == 2
            and pair["source"]["component"] != pair["target"]["component"], "Expected two distinct contact sides")
    return rows, components


def _expected(bolt):
    """Actions on the two solids, each about its own bearing center (N and Nm)."""
    raw = np.array(bolt["data_raw"], dtype=float)
    require(raw.shape == (16,) and np.isfinite(raw).all() and np.all(raw[12:] == 0),
            "Expected the 16 SI connector values and zero torque")
    force = raw[:3]+raw[4:7]
    moment = raw[8:11]
    axis = np.asarray(bolt["axis_nut_to_head"])
    require(raw[11] >= 0 and abs(np.linalg.norm(moment)-raw[11]) <= 2e-7*max(1., raw[11])
            and abs(moment @ axis) <= 2e-7*max(1., raw[11]), "Inconsistent bending components")
    span = np.subtract(bolt["head"]["center_m"], bolt["nut"]["center_m"])
    return {"head": (-force, -moment), "nut": (force, moment+np.cross(span, force))}


def wrench(x, f, center_mm):
    """Generalized load on one body, about the stated point."""
    return f.sum(axis=0), np.cross(x-center_mm, f).sum(axis=0)/1000


def _compare(actual, expected, center_mm, limits):
    force, moment = actual
    ref_f, ref_m = expected
    df, dm = float(np.linalg.norm(force-ref_f)), float(np.linalg.norm(moment-ref_m))
    return dict(about_mm=np.asarray(center_mm).tolist(), force_N=force.tolist(), moment_Nm=moment.tolist(),
                reference_force_N=ref_f.tolist(), reference_moment_Nm=ref_m.tolist(),
                force_error_N=df, moment_error_Nm=dm,
                within_balance_bounds=df <= limits["force_tolerance_N"] and dm <= limits["moment_tolerance_Nm"])


def _native(request, receipt, read):
    result = archive._json(read("reopened/result.json"))
    bolts = archive._json(read("reopened/bolt-results.json"))["bolts"]
    contact = archive._json(read("reopened/contact-result.json"))
    require(result["result_step"] == 1 and result["frame"] == "model_global"
            and result["cwr_sha256"] == receipt["cwr_sha256"] and result["bolts"] == bolts and len(bolts) == 2
            and result["local_contact"] == contact, "Inconsistent reopened results")
    require(contact["step"] == 1 and contact["frame"] == "assembly_global" and contact["activation"] == "active"
            and contact["friction_coefficient"] == 0 and len(contact["observations"]) == 1
            and contact["observations"][0]["type"] == "normal", "Need one active frictionless contact")
    pair = request["create"]["no_penetration_pair"]
    for side in ("source", "target"):
        require(contact[side+"_instance"] == pair[side]["component"], "Inconsistent contact instance")
        if "binding" in contact:
            binding = contact["binding"]
            require(binding["cwr_sha256"] == result["cwr_sha256"]
                    and binding[side+"_face_id"] == pair[side]["face_id"], "Inconsistent contact binding")
    return result


def _assess(request, result, groups, components, ids, labels, x, cells, f):
    limits = request["balance"]
    require(all(archive._numeric(limits[k]) and limits[k] > 0 for k in ("force_tolerance_N", "moment_tolerance_Nm")),
            "Expected positive approved balance tolerances")
    origin = np.zeros(3)
    free = np.ones(len(x), dtype=bool)
    for role, (_, nodes) in groups.items():
        if role != "load":
            faces._triangles(cells, nodes, x)
        free[nodes] = False
    expected_m = {name: np.zeros(3) for name in components}
    checks, diagnostics, failures = {}, {}, []

    def check(key, nodes, center, expected):
        row = _compare(wrench(x[nodes], f[nodes], center), expected, center, limits)
        checks[key] = dict(row, nodes=len(nodes))
        if not row["within_balance_bounds"]:
            failures.append(key)
        return checks[key]

    for index, bolt in enumerate(result["bolts"], 1):
        expect = _expected(bolt)
        both = []
        for role in ("head", "nut"):
            end = bolt[role]
            part = end["instance"]
            nodes, ring, center, width = _annulus(end, ids, x, cells, labels == components[part])
            require(free[nodes].all(), "A bearing footprint overlaps another boundary")
            free[nodes] = False
            both.extend(nodes)
            row = check(f"bolt_{index}_{role}", nodes, center, expect[role])
            normal = np.asarray(end["normal"])
            compression = float(-normal @ row["force_N"])
            row.update(instance=part, connector=bolt["name"], **width,
                       compression_N=compression, shear_on_solid_N=(row["force_N"]+compression*normal).tolist(),
                       node_ids=ids[nodes].tolist(), outer_loop_nodes=len(ring),
                       outer_loop_only_force_N=f[ring].sum(axis=0).tolist())
            force, moment = expect[role]
            expected_m[part] += moment + np.cross(center/1000, force)
        check(f"bolt_{index}_pair", both, origin, (origin, origin))

    for role, name in (("support", "support_union"), ("load", "applied")):
        if role not in groups:
            continue
        group, nodes = groups[role]
        ref = result["balance"][name]
        force = np.asarray(ref["force_N"])
        moment = np.asarray(ref["moment_about_global_origin_Nm"])
        check(role, nodes, origin, (force, moment)).update(instance=group["component"])
        expected_m[group["component"]] += moment
        if role == "load":
            weights, linear = _load_weights(cells, nodes, x)
            area = float(weights.sum())
            cad = group["area_mm2"]
            require(archive._numeric(cad) and cad > 0 and area > 0, "Invalid loaded area")
            delta = f[nodes]-weights[:, None]/area*force
            error = float(np.linalg.norm(delta))
            diagnostics["uniform_load"] = dict(cad_mm2=cad, subdivided_mm2=linear, curved_mm2=area,
                subdivided_relative_error=abs(linear/cad-1), curved_relative_error=abs(area/cad-1),
                curved_centroid_mm=(weights @ x[nodes]/area).tolist(), nodal_l2_error_N=error)
            if error > limits["force_tolerance_N"]:
                failures.append("load_nodal_l2")

    contact = result["local_contact"]
    for role in ("source", "target"):
        group, nodes = groups[role]
        part = group["component"]
        ref = np.asarray(contact["observations"][0][role+"_N"])
        # There is no measured contact couple. Infer its reference from all
        # other archived loads on this body, independently of the displacement.
        check(role, nodes, origin, (ref, -expected_m[part])).update(instance=part)
        require(np.linalg.norm(ref) > 0, "Active contact has no force")
        normal = ref/np.linalg.norm(ref)
        require(np.isfinite(normal).all() and abs((x[nodes]-x[nodes[0]]) @ normal).max() <= RING_TOL_MM,
                "Contact must be planar with nonzero normal force")
        weights = f[nodes] @ normal
        diagnostics[role+"_normal_center_mm"] = (
            (weights @ x[nodes]/weights.sum()).tolist() if weights.sum() > 0 else None)
    contact_nodes = np.concatenate([groups[k][1] for k in ("source", "target")])
    check("contact_pair", contact_nodes, origin, (origin, origin))
    for part, label in components.items():
        assigned = np.flatnonzero((labels == label) & ~free)
        check("body_"+part, assigned, origin, (origin, origin))
    residual = float(np.linalg.norm(f[free]))
    diagnostics.update(free_nodes=int(free.sum()), free_l2_N=residual,
                       free_max_N=float(np.linalg.norm(f[free], axis=1).max(initial=0)))
    if residual > limits["force_tolerance_N"]:
        failures.append("free_nodal_l2")
    return dict(checks=checks, diagnostics=diagnostics, balance_bounds=limits, reasons=failures,
                transfer_consistent=not failures)


def evaluate(level):
    request, receipt, read = archive._archive(level)
    create = request["create"]
    archive._fields(create, "material fixed_faces face_forces bonded_pairs bolts no_penetration_pair",
                    "common-material two-bolt study")
    result = _native(request, receipt, read)
    ids, x, cells, u, topology = _mesh(read, result)
    labels = _parts(cells, len(ids))
    groups, components = _groups(request, read, ids, labels)
    definition = archive._json(read("reopened/definition-reopened.json"))["definition"]
    young, nu = _material(definition, create, set(components))
    f, minimum = recover(x, cells, u, young, nu)
    report = _assess(request, result, groups, components, ids, labels, x, cells, f)
    sid, stress = archive._table(read("reopened/equivalent-stress.csv"), "id,von_MPa")
    require(np.array_equal(ids, sid), "Stress node IDs differ")
    report["diagnostics"]["global_peak_support"] = _peak_support(ids, x, cells, stress[:, 0], report["checks"])
    return dict(scope="single_archive_two_bolt_discrete_equilibrium", source=level, verification=receipt,
                model_sha256=request["model_sha256"], mesh_scale=request["mesh_scale"], step=1,
                case_kind=result["bolts"][0]["case_kind"], frame="assembly_global",
                material=dict(young_MPa=young, poisson=nu), mesh=dict(nodes=len(x), elements=len(cells),
                    min_sampled_jacobian_ratio=minimum, **topology),
                strain_energy_solids_Nmm=float(.5*np.sum(u*f)),
                explicit_contact_binding="binding" in result["local_contact"],
                contact_moment_reference="inferred_by_body_balance_at_global_origin",
                local_convergence=None, contact_pressure=None, design_acceptance=None, **report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--request-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        require(not args.output.exists(), "Choose a new output file")
        level = dict(manifest=str(args.manifest.absolute()), manifest_sha256=args.sha256,
                     approved_request=str(args.request.absolute()), request_sha256=args.request_sha256)
        result = evaluate(level)
        result["module_sha256"] = {name: archive._digest(Path(__file__).with_name(name).read_bytes())
            for name in ("bolt_transfer.py", "assembly_convergence.py", "assembly_face_study.py",
                         "audit_tet10_jacobians.py", "machine_loads.py")}
        data = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(data+"\n")
    except (ArithmeticError, ValueError, TypeError, KeyError, IndexError, np.linalg.LinAlgError,
            OSError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(transfer_consistent=result["transfer_consistent"], reasons=result["reasons"],
                          output=str(args.output))))
    return 0 if result["transfer_consistent"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
