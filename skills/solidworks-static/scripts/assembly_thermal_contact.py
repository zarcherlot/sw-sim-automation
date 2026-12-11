"""Solve steady thermal contact on the Tet10 mesh from read-assembly-thermal-contact."""

import argparse
import hashlib
import json
from pathlib import Path
import warnings

import numpy as np
from scipy.sparse.linalg import MatrixRankWarning, spsolve

from steady_solid_thermal import (
    TRI_QUADRATURE, conduction, exterior_topology, local_matrix, number, read_tables, require,
    select_exterior, surface_mass,
)
from triangle_shape import shape as triangle_shape


GEOMETRY_TOLERANCE_M = 2e-7
AREA_RELATIVE_TOLERANCE = 2e-5


def pinned(path, digest):
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest.lower(), f"Fingerprint differs: {path}")
    return data


def cross2(a, b):
    return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]


def triangle_overlap(first, second):
    """Clip one triangle by the oriented half planes of the other."""
    direction = np.sign(cross2(second[1] - second[0], second[2] - second[0]))
    polygon = list(first)
    for start, end in zip(second, np.roll(second, -1, axis=0)):
        if not polygon:
            break
        previous = polygon[-1]
        old = direction * cross2(end - start, previous - start)
        clipped = []
        for point in polygon:
            new = direction * cross2(end - start, point - start)
            if (old >= 0) != (new >= 0):
                clipped.append(previous + (point - previous) * (old / (old - new)))
            if new >= 0:
                clipped.append(point)
            previous, old = point, new
        polygon = clipped
    return polygon


def contact_operator(xy, source, target, resistance):
    """Integrate (T_source - T_target)^2/R'' on common planar subtriangles."""
    left, right = xy[source[:, :3]], xy[target[:, :3]]
    left_area = np.abs(cross2(left[:, 1] - left[:, 0], left[:, 2] - left[:, 0])) / 2
    right_area = np.abs(cross2(right[:, 1] - right[:, 0], right[:, 2] - right[:, 0])) / 2
    low, high = right.min(axis=1), right.max(axis=1)
    covered_left, covered_right = np.zeros(len(left)), np.zeros(len(right))
    left_inverse = np.linalg.inv((left[:, 1:] - left[:, :1]).swapaxes(1, 2))
    right_inverse = np.linalg.inv((right[:, 1:] - right[:, :1]).swapaxes(1, 2))
    grid = np.asarray(TRI_QUADRATURE)
    connectivity, blocks = [], []
    for i, triangle in enumerate(left):
        possible = np.flatnonzero(np.all(low <= triangle.max(axis=0), axis=1) &
                                  np.all(high >= triangle.min(axis=0), axis=1))
        for j in possible:
            polygon = triangle_overlap(triangle, right[j])
            if len(polygon) < 3:
                continue
            block = np.zeros((12, 12))
            area = 0.
            for a, b in zip(polygon[1:-1], polygon[2:]):
                u, v = a - polygon[0], b - polygon[0]
                subarea = abs(cross2(u, v)) / 2
                if subarea <= 1e-14 * min(left_area[i], right_area[j]):
                    continue
                samples = polygon[0] + grid[:, :1] * u + grid[:, 1:2] * v
                s = (samples - triangle[0]) @ left_inverse[i].T
                t = (samples - right[j, 0]) @ right_inverse[j].T
                ns = np.array([triangle_shape(np.r_[1 - u.sum(), u], 6)[0] for u in s])
                nt = np.array([triangle_shape(np.r_[1 - u.sum(), u], 6)[0] for u in t])
                jump = np.column_stack((ns, -nt))
                block += jump.T @ ((grid[:, 2] * subarea / resistance)[:, None] * jump)
                area += subarea
            if area > 0:
                connectivity.append(np.r_[source[i], target[j]])
                blocks.append(block)
                covered_left[i] += area
                covered_right[j] += area
    require(np.allclose(covered_left, left_area, atol=0, rtol=AREA_RELATIVE_TOLERANCE) and
            np.allclose(covered_right, right_area, atol=0, rtol=AREA_RELATIVE_TOLERANCE),
            "Contact triangulations do not cover the same complete interface on both sides")
    return local_matrix(np.asarray(connectivity), np.asarray(blocks), len(xy)), float(covered_left.sum())


def take_face(ids, xyz, triangles, owners, labels, used, bound_bodies, spec, name):
    nodes, mask = select_exterior(ids, triangles, dict(spec, id=name))
    require(not np.any(used & mask), f"An exterior triangle is selected twice: {name}")
    used |= mask
    bodies = np.unique(labels[owners[mask]])
    require(bodies.size == 1, f"Archived thermal face spans multiple mesh bodies: {name}")
    instance = spec["instance"]
    require(bound_bodies.setdefault(instance, bodies[0]) == bodies[0], f"Mesh ownership differs for {instance}")
    normal = np.asarray(spec["normal_global"], dtype=float)
    origin = np.asarray(spec["point_global_m"], dtype=float)
    require(normal.shape == origin.shape == (3,) and np.isclose(np.linalg.norm(normal), 1) and
            np.all(np.abs((xyz[nodes] - origin) @ normal) <= GEOMETRY_TOLERANCE_M),
            f"Mesh nodes do not lie on the archived CAD plane: {name}")
    tri = triangles[mask]
    weights = surface_mass(xyz[tri]).sum(axis=2)
    area = float(weights.sum())
    require(np.isclose(area, number(spec["area_m2"], "CAD face area"), atol=0, rtol=AREA_RELATIVE_TOLERANCE),
            f"Mesh area differs from the archived CAD face: {name}")
    return nodes, tri, normal, origin, area, weights


def solve(archive, node_bytes, element_bytes):
    require(archive["global_type"] == 1 and archive["component_contact_count"] == 1,
            "The independent model requires global free thermal contact and only the recorded interfaces")
    ids, xyz, tet, _ = read_tables(node_bytes, element_bytes)
    require(len(ids) == archive["NodeCount"] and len(tet) == archive["ElementCount"], "Native mesh counts differ")
    triangles, owners, _, labels = exterior_topology(tet)
    used = np.zeros(len(triangles), dtype=bool)
    bound, contacts, boundaries = {}, [], []
    contact_records = archive["contacts"] if archive["schema_version"] == 2 else [archive["contact"]]
    require(len(contact_records) > 0, "Expected at least one archived distributed thermal interface")
    for contact in contact_records:
        name = contact.get("name", contact["ContactName"])
        a, b = contact["source"], contact["target"]
        require(a["instance"] != b["instance"], f"Expected distinct source and target instances: {name}")
        first = take_face(ids, xyz, triangles, owners, labels, used, bound, a, name + " source")
        second = take_face(ids, xyz, triangles, owners, labels, used, bound, b, name + " target")
        source, tri_a, normal, origin, _, weight_a = first
        target, tri_b, opposite, _, _, weight_b = second
        require(not np.intersect1d(source, target).size and abs(normal @ opposite + 1) <= 1e-7 and
                np.all(np.abs((xyz[target] - origin) @ normal) <= GEOMETRY_TOLERANCE_M),
                f"Contact must have two independent node sets on opposed coincident planes: {name}")
        u = np.eye(3)[np.argmin(np.abs(normal))]
        u -= normal * (u @ normal)
        u /= np.linalg.norm(u)
        uv = (xyz - origin) @ np.column_stack((u, np.cross(normal, u)))
        resistance = number(contact["resistance_m2_K_W"], "distributed thermal resistance")
        require(resistance > 0, f"Expected positive distributed resistance: {name}")
        matrix, area = contact_operator(uv, tri_a, tri_b, resistance)
        contacts.append(dict(name=name, source_instance=a["instance"], target_instance=b["instance"],
                             source=source, target=target, tri_a=tri_a, tri_b=tri_b, weight_a=weight_a,
                             weight_b=weight_b, matrix=matrix, area_m2=area, resistance_m2_K_W=resistance))

    temperatures = np.full(len(ids), np.nan)
    for boundary in archive["boundaries"]:
        for spec in boundary["faces"]:
            name = boundary["Name"]
            nodes, _, _, _, _, _ = take_face(ids, xyz, triangles, owners, labels, used, bound, spec, name)
            value = number(boundary["temperature_K"], "absolute boundary temperature")
            require(value >= 0 and np.isnan(temperatures[nodes]).all(),
                    f"Fixed thermal faces must have distinct node sets: {name}")
            temperatures[nodes] = value
            boundaries.append((name, spec["instance"], nodes, value))
    materials = {body["instance"]: body["material"] for body in archive["bodies"]}
    require(len(materials) == len(archive["bodies"]) == len(bound) == labels.max() + 1 and
            set(materials) == set(bound) == set(archive["component_instances"]) and len(set(bound.values())) == len(bound),
            "Expected one separately meshed and bound solid per active instance")
    body_nodes = {name: np.unique(tet[labels == label]) for name, label in bound.items()}
    require(sum(len(nodes) for nodes in body_nodes.values()) == len(ids), "Native assembly bodies share mesh nodes")
    coefficients = np.empty(len(bound))
    for name, material in materials.items():
        props = {p["key"]: p for p in material["properties"]}
        k = number(props["KX"]["scalar_SI"], "isotropic conductivity")
        require(k > 0 and all(not prop["temperature_dependent"] for prop in props.values()) and
                all(props.get(key, {}).get("scalar_SI", 0) in (0, k) for key in ("KY", "KZ")),
                f"Expected constant isotropic conductivity: {name}")
        coefficients[bound[name]] = k
    bulk, volume, minimum_det = conduction(xyz, tet, coefficients[labels])
    stiffness = sum((pair["matrix"] for pair in contacts), bulk)
    known = np.isfinite(temperatures)
    require(known.any(), "Expected fixed thermal boundaries")
    with warnings.catch_warnings():
        warnings.simplefilter("error", MatrixRankWarning)
        temperatures[~known] = spsolve(stiffness[~known][:, ~known], -(stiffness[~known][:, known] @ temperatures[known]))
    require(np.isfinite(temperatures).all(), "The temperature solution has nonfinite values")
    residual = stiffness @ temperatures
    boundary_rows = [dict(name=name, instance=instance, temperature_K=temperature, node_count=len(nodes),
                          heat_into_model_W=float(residual[nodes].sum()))
                     for name, instance, nodes, temperature in boundaries]
    transfer_rows = []
    for pair in contacts:
        a, b = pair["source"], pair["target"]
        flux = pair["matrix"] @ temperatures
        temp_a = np.average(temperatures[pair["tri_a"]], weights=pair["weight_a"])
        temp_b = np.average(temperatures[pair["tri_b"]], weights=pair["weight_b"])
        transfer_rows.append(dict(
            name=pair["name"], source_instance=pair["source_instance"], target_instance=pair["target_instance"],
            source_nodes=len(a), target_nodes=len(b), area_m2=pair["area_m2"], resistance_m2_K_W=pair["resistance_m2_K_W"],
            source_temperature_K=float(temp_a), target_temperature_K=float(temp_b), jump_K=float(temp_a - temp_b),
            source_to_target_W=float(flux[a].sum()), target_to_source_W=float(flux[b].sum()),
            action_reaction_W=float(flux[a].sum() + flux[b].sum())))
    body_balance = {name: sum(row["heat_into_model_W"] for row in boundary_rows if row["instance"] == name)
                    for name in bound}
    for row in transfer_rows:
        body_balance[row["source_instance"]] -= row["source_to_target_W"]
        body_balance[row["target_instance"]] -= row["target_to_source_W"]
    report = dict(nodes=len(ids), elements=len(tet), mesh_volume_m3=volume, minimum_jacobian_m3=minimum_det,
                  interfaces=transfer_rows, boundaries=boundary_rows, body_balance_W=body_balance,
                  global_balance_W=sum(row["heat_into_model_W"] for row in boundary_rows),
                  maximum_free_node_residual_W=float(np.abs(residual[~known]).max(initial=0)))
    return report, ids, temperatures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive-sha256", required=True)
    args = parser.parse_args()
    require(not args.output.exists(), "Choose a new output directory")
    archive = json.loads(pinned(args.archive, args.archive_sha256))
    require(archive["schema_version"] in (1, 2) and archive["native_solver_invoked"] is False,
            "Expected an independently reopened native thermal contact archive")
    model = Path(archive["model"])
    pinned(model, archive["model_sha256"])
    pinned(Path(archive["cwr"]), archive["cwr_sha256"])
    for path, digest in archive["component_sha256"].items():
        component = (model.parent / path).resolve()
        require(component.is_relative_to(model.parent.resolve()), f"Component lies outside its model package: {path}")
        pinned(component, digest)
    node_bytes = pinned(args.archive.with_name("nodes.csv"), archive["tables"]["nodes_sha256"])
    element_bytes = pinned(args.archive.with_name("tet10.csv"), archive["tables"]["elements_sha256"])
    report, ids, temperatures = solve(archive, node_bytes, element_bytes)
    args.output.mkdir()
    field = args.output / "temperature.csv"
    np.savetxt(field, np.column_stack((ids, temperatures)), fmt=("%d", "%.17g"), delimiter=",", header="id,temperature_K",
               comments="")
    report.update(schema_version=1, source="independent Tet10 conduction with planar distributed contact resistance",
                  archive=str(args.archive.resolve()), archive_sha256=args.archive_sha256.lower(),
                  native_cwr_sha256=archive["cwr_sha256"], native_mesh_tables=archive["tables"],
                  temperature_sha256=hashlib.sha256(field.read_bytes()).hexdigest())
    (args.output / "thermal-contact-solve.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
