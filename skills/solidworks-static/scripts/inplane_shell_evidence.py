"""Audit fixed-direction edge pressure and in-plane fields on a straight Tri6 mesh."""

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path

import numpy as np

from planar_displacement import digest, order_surface_mids, require
from triangle_shape import EDGES, shape


def finite(value, dimensions):
    array = np.asarray(value, dtype=float)
    require(array.shape == dimensions and np.isfinite(array).all(), f"Expected finite data of shape {dimensions}")
    return array


def unit(vector):
    axis = finite(vector, (3,))
    require(abs(np.linalg.norm(axis) - 1) <= 1e-8, "Direction must be a global unit vector")
    return axis


def source(record, base):
    path = (base / record["path"]).resolve()
    actual = digest(path)
    require("sha256" not in record or record["sha256"].lower() == actual, f"Source fingerprint differs: {path}")
    return path, {"path": path.as_posix(), "sha256": actual}


def rows(path, node_key, columns, convert):
    result = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        expected = [node_key, *columns]
        require(len(set(expected)) == len(expected) and set(expected) <= set(reader.fieldnames or []),
                f"Missing or repeated selected columns: {path}")
        for row in reader:
            identifier = int(row[node_key])
            require(identifier > 0 and identifier not in result, f"Invalid or duplicate ID {identifier}: {path}")
            result[identifier] = [convert(row[column]) for column in columns]
    require(bool(result), f"Empty table: {path}")
    return result


def vector_field(record, base, axes):
    path, receipt = source(record, base)
    dimension = {"global": 3, "plane": 2}[record["frame"]]
    columns = record["components"]
    factor = float(record["scale_to_si"])
    require(len(columns) == dimension and np.isfinite(factor) and factor > 0, f"Invalid field settings: {path}")
    data = rows(path, record.get("id_column", "id"), columns, float)
    ids = list(data)
    values = finite(list(data.values()), (len(ids), dimension)) * factor
    require(np.isfinite(values).all(), f"Converted field is not finite: {path}")
    world = values if dimension == 3 else values @ axes
    return dict(zip(ids, world)), receipt


def prepare_triangles(xy, elements, tolerance):
    incident_edges = defaultdict(list)
    conns = []
    used = set()
    for identifier, nodes in elements.items():
        require(len(set(nodes)) == 6 and all(0 <= index < len(xy) for index in nodes),
                f"Invalid connectivity in element {identifier}")
        a, b, c = xy[nodes[:3]]
        area2 = np.linalg.det(np.array([b - a, c - a]))
        require(abs(area2) > tolerance**2, f"Degenerate element {identifier}")
        corners = nodes[:3] if area2 > 0 else [nodes[0], nodes[2], nodes[1]]
        tri = order_surface_mids(corners, nodes[3:], xy)
        require(np.max(np.linalg.norm(xy[list(tri[3:])] - xy[list(corners)][EDGES].mean(axis=1), axis=1)) <= tolerance,
                f"Midside nodes must be straight and centered in element {identifier}")
        used.update(tri)
        conns.append(tri)
        for (i, j), mid in zip(EDGES, tri[3:]):
            first, last = sorted((tri[i], tri[j]))
            incident_edges[first, last].append(mid)
    require(len(used) == len(xy), "Mesh contains unconnected nodes")
    boundary = []
    for (first, last), mids in incident_edges.items():
        require(len(mids) <= 2 and len(set(mids)) == 1, "Nonconforming or nonmanifold triangle edge")
        if len(mids) == 1:
            boundary.append((first, last, mids[0]))
    require(bool(boundary), "Mesh contains no exterior edges")
    return np.asarray(conns), np.asarray(boundary)


def segment_edges(segments, xyz, boundary, tolerance):
    require(bool(segments), "At least one exterior CAD segment is required")
    positions = xyz[boundary[:, :2]]
    result = []
    for segment in segments:
        start, end = finite(segment, (2, 3))
        length = np.linalg.norm(end - start)
        require(length > 2*tolerance, "CAD segment is too short to bind unambiguously")
        direction = (end - start) / length
        along = (positions - start) @ direction
        across = (positions - start) - along[..., None] * direction
        good = ((np.linalg.norm(across, axis=-1) <= tolerance)
                & (along >= -tolerance) & (along <= length + tolerance)).all(axis=1)
        matched = np.flatnonzero(good)
        spans = np.sort(along[matched], axis=1)
        order = spans[:, 0].argsort()
        spans, matched = spans[order], matched[order]
        require(len(spans) > 0 and abs(spans[0, 0]) <= tolerance and abs(spans[-1, 1] - length) <= tolerance
                and np.all(np.abs(spans[:-1, 1] - spans[1:, 0]) <= tolerance),
                f"CAD segment does not bind to a complete exterior mesh chain: {segment}")
        chain = np.take_along_axis(boundary[matched, :2], np.argsort(along[matched], axis=1), axis=1)
        require(np.array_equal(chain[:-1, 1], chain[1:, 0]), "CAD segment crosses a disconnected mesh boundary")
        result.extend(matched.tolist())
    require(len(set(result)) == len(result), "CAD segments overlap on at least one exterior mesh edge")
    return boundary[result]


def edge_length(xyz, edges):
    return np.linalg.norm(xyz[edges[:, 1]] - xyz[edges[:, 0]], axis=1)


def dead_pressure(request, xyz, boundary, normal, thickness, time, tolerance):
    load = np.zeros_like(xyz)
    groups = []
    names = set()
    for group in request:
        name = group["name"]
        require(name not in names, f"Duplicate pressure group {name}")
        names.add(name)
        direction = unit(group["direction_global"])
        require(abs(direction @ normal) <= 1e-8, "Edge pressure must be in the reference plane")
        curve = finite(group["time_multiplier"], (len(group["time_multiplier"]), 2))
        require(len(curve) > 1 and np.all(np.diff(curve[:, 0]) > 0) and curve[0, 0] <= time <= curve[-1, 0],
                "Pressure multipliers must cover the reading time without extrapolation")
        p_base = float(group["reference_pressure_pa"])
        require(np.isfinite(p_base), "Reference pressure must be finite")
        factor = float(np.interp(time, *curve.T))
        pressure = p_base * factor
        require(np.isfinite(pressure), f"Nonfinite effective pressure in {name}")
        edges = segment_edges(group["segments_m"], xyz, boundary, tolerance)
        lengths = edge_length(xyz, edges)
        nodal_force = pressure * thickness * lengths[:, None, None] * (np.array([1, 1, 4])[None, :, None]/6)
        np.add.at(load, edges, nodal_force * direction)
        groups.append({"name": name, "segments_m": group["segments_m"], "mesh_segment_count": len(edges),
                       "reference_pressure_pa": p_base, "time_multiplier": factor, "pressure_pa": pressure,
                       "reference_edge_length_m": float(lengths.sum()), "direction_global": direction.tolist(),
                       "resultant_global_N": (direction * pressure * thickness * lengths.sum()).tolist()})
    return load, groups


def probe_result(probe, ids, xyz, u, edges, tolerance):
    component = unit(probe["component_global"])
    values = u @ component
    edge_values = values[edges]
    lower, upper = float(edge_values.min()), float(edge_values.max())
    lengths = edge_length(xyz, edges)
    a = 2 * (edge_values[:, 0] + edge_values[:, 1] - 2*edge_values[:, 2])
    b = -3*edge_values[:, 0] - edge_values[:, 1] + 4*edge_values[:, 2]
    stationary = np.divide(-b, 2*a, out=np.zeros_like(b), where=a != 0)
    use = (0 < stationary) & (stationary < 1)
    inner = ((a*stationary+b)*stationary + edge_values[:, 0])[use]
    result = {"component_global": component.tolist(), "reference_edge_length_m": float(lengths.sum()),
              "node_ids": ids[np.unique(edges)].tolist(), "nodal_range_m": [lower, upper],
              "quadratic_range_m": [min(lower, float(inner.min())) if len(inner) else lower,
                                    max(upper, float(inner.max())) if len(inner) else upper],
              "reference_length_mean_m": float(lengths @ (edge_values @ [1/6, 1/6, 4/6]) / lengths.sum())}
    if "point_m" in probe:
        point = finite(probe["point_m"], (3,))
        ends = xyz[edges[:, 1]] - xyz[edges[:, 0]]
        offsets = point - xyz[edges[:, 0]]
        param = np.sum(offsets * ends, axis=1) / lengths**2
        distance = np.linalg.norm(offsets - ends * param[:, None], axis=1)
        choices = np.flatnonzero((distance <= tolerance) & (param >= -tolerance/lengths)
                                 & (param <= 1 + tolerance/lengths))
        require(len(choices) > 0, "Measure point lies outside the selected reference edge")
        if len(choices) > 1:
            corners = [edges[i, int(param[i] > 0.5)] for i in choices]
            require(len(set(corners)) == 1 and all(np.linalg.norm(point - xyz[n]) <= tolerance for n in corners),
                    "Measure point ambiguously matches multiple mesh segments")
        i = choices[0]
        s = float(np.clip(param[i], 0, 1))
        weights = np.array([(1-s)*(1-2*s), s*(2*s-1), 4*s*(1-s)])
        result["point"] = {"xyz_m": point.tolist(), "node_ids": ids[edges[i]].tolist(), "weights": weights.tolist(),
                           "value_m": float(weights @ edge_values[i])}
    return result


def biot_internal(xy, connectivity, displacement, young, poisson, thickness):
    require(np.isfinite(young) and young > 0 and -1 < poisson < 0.5, "Invalid isotropic material")
    mu = young / (2*(1+poisson))
    lam = young * poisson / (1-poisson**2)
    points = [(np.full(3, 1/3), 0.1125)]
    for vertex, weight in ((0.059715871789770, 0.066197076394253),
                           (0.797426985353087, 0.0629695902724135)):
        bary = np.array([vertex, (1-vertex)/2, (1-vertex)/2])
        points.extend((np.roll(bary, i), weight) for i in range(3))
    internal = np.zeros_like(xy)
    energy = 0.0
    area = 0.0
    min_det = np.inf
    strain_range = [np.inf, -np.inf]
    for bary, weight in points:
        _, dshape = shape(bary, 6)
        jac = xy[connectivity].transpose(0, 2, 1) @ dshape
        jac_det = np.linalg.det(jac)
        require(np.all(jac_det > 0), "Reference element is inverted")
        gradients = dshape @ np.linalg.inv(jac)
        deformation = np.eye(2) + displacement[connectivity].transpose(0, 2, 1) @ gradients
        current_det = float(np.linalg.det(deformation).min())
        require(current_det > 0, "Current element is inverted")
        left, stretch, right = np.linalg.svd(deformation)
        rotation = left @ right
        strain = rotation.transpose(0, 2, 1) @ deformation - np.eye(2)
        trace = (stretch-1).sum(axis=1)
        nominal = rotation @ (2*mu*strain + lam*trace[:, None, None]*np.eye(2))
        darea = weight * jac_det
        volume = thickness * darea
        local_force = gradients @ nominal.transpose(0, 2, 1) * volume[:, None, None]
        np.add.at(internal, connectivity, local_force)
        energy += float(volume @ (mu * np.sum((stretch-1)**2, axis=1) + 0.5*lam*trace**2))
        area += float(darea.sum())
        min_det = min(min_det, current_det)
        strain_range = [min(strain_range[0], float(stretch.min()-1)), max(strain_range[1], float(stretch.max()-1))]
    return internal, {"strain_energy_J": energy, "reference_area_m2": area,
                      "area_ratio_min": min_det, "biot_principal_strain_range": strain_range}


def balance(load, support, current, origin):
    force = load.sum(axis=0)
    reaction = support.sum(axis=0)
    arm = current - origin
    applied_moment = np.cross(arm, load).sum(axis=0)
    support_moment = np.cross(arm, support).sum(axis=0)
    return {"reference_origin_m": origin.tolist(), "applied_force_global_N": force.tolist(),
            "support_force_global_N": reaction.tolist(), "force_residual_global_N": (force+reaction).tolist(),
            "applied_moment_global_Nm": applied_moment.tolist(), "support_moment_global_Nm": support_moment.tolist(),
            "moment_residual_global_Nm": (applied_moment+support_moment).tolist()}


def audit(request, base):
    plane = request["plane"]
    origin = finite(plane["origin_m"], (3,))
    axes = np.stack([unit(plane[key]) for key in ("axis_u", "axis_v")])
    require(abs(axes[0] @ axes[1]) <= 1e-8, "Plane axes must be orthogonal")
    normal = np.cross(*axes)
    tolerance = float(plane["geometry_tolerance_m"])
    thickness = float(request["thickness_m"])
    time = float(request["time_s"])
    require(np.isfinite([tolerance, thickness, time]).all() and tolerance > 0 and thickness > 0,
            "Geometry tolerance and thickness must be positive")
    nodes_file, nodes_source = source(request["nodes"], base)
    elements_file, element_source = source(request["elements"], base)
    xyz_table = rows(nodes_file, "id", ("x_m", "y_m", "z_m"), float)
    ids = np.array(sorted(xyz_table))
    indexes = {node: i for i, node in enumerate(ids)}
    xyz = finite([xyz_table[node] for node in ids], (len(ids), 3))
    relative = xyz - origin
    require(np.max(np.abs(relative @ normal)) <= tolerance, "Nodes do not lie in the stated reference plane")
    cell_table = rows(elements_file, "id", [f"n{i}" for i in range(1, 7)], int)
    require(all(node in indexes for cell in cell_table.values() for node in cell), "Element references an unknown node")
    elements = {element: [indexes[node] for node in cell] for element, cell in cell_table.items()}
    xy = relative @ axes.T
    connectivity, boundary = prepare_triangles(xy, elements, tolerance)
    fixed = np.unique(segment_edges(request["fixed_edges_m"], xyz, boundary, tolerance))
    load, groups = dead_pressure(request["pressure_groups"], xyz, boundary, normal, thickness, time, tolerance)
    disp_data, disp_source = vector_field(request["displacements"], base, axes)
    require(set(disp_data) == set(ids), "Displacement table must cover the mesh nodes")
    u = np.stack([disp_data[node] for node in ids])
    normal_u = float(np.max(np.abs(u @ normal)))
    maximum_fixed_u = float(np.max(np.linalg.norm(u[fixed], axis=1)))
    displacement_tolerance = float(request["displacement_tolerance_m"])
    require(np.isfinite(displacement_tolerance) and displacement_tolerance > 0 and
            max(normal_u, maximum_fixed_u) <= displacement_tolerance, "Displacement field violates stated restraint")
    results = {"schema_version": 1, "time_s": time, "nodes": len(ids), "elements": len(elements), "element_type": "Tri6",
               "raw_inputs": {"nodes": nodes_source, "elements": element_source, "displacements": disp_source},
               "plane_normal_global": normal.tolist(), "fixed_node_ids": ids[fixed].tolist(),
               "max_fixed_displacement_m": maximum_fixed_u, "max_normal_displacement_m": normal_u,
               "loads": groups, "probes": {}}
    for name, probe in request["probes"].items():
        edge_group = segment_edges(probe["segments_m"], xyz, boundary, tolerance)
        results["probes"][name] = probe_result(probe, ids, xyz, u, edge_group, tolerance)
    current = xyz + u
    origin_for_moment = finite(request.get("moment_origin_m", origin), (3,))
    if "reactions" in request:
        raw, reaction_source = vector_field(request["reactions"], base, axes)
        require(set(raw) == set(ids[fixed]), "Reaction table must contain each fixed node exactly once")
        raw_support = np.stack([raw[node] for node in ids[fixed]])
        convention = request["reactions"]["convention"]
        require(convention in ("support_reaction", "includes_applied"), "Unknown reaction convention")
        support = np.zeros_like(load)
        correction = load[fixed] if convention == "includes_applied" else np.zeros_like(raw_support)
        support[fixed] = raw_support - correction
        results["raw_inputs"]["reactions"] = reaction_source
        results["reaction_readback"] = balance(load, support, current, origin_for_moment) | {
            "convention": convention, "raw_sum_global_N": raw_support.sum(axis=0).tolist(),
            "subtracted_support_load_global_N": correction.sum(axis=0).tolist()}
    if "biot_material" in request:
        material = request["biot_material"]
        internal, values = biot_internal(xy, connectivity, u @ axes.T, float(material["young_pa"]),
                                         float(material["poisson"]), thickness)
        residual = internal @ axes - load
        recovered = np.zeros_like(load)
        recovered[fixed] = residual[fixed]
        residual[fixed] = 0
        results["biot_field"] = values | balance(load, recovered, current, origin_for_moment) | {
            "max_free_residual_N": float(np.max(np.linalg.norm(residual, axis=1)))}
        if "reactions" in request:
            results["biot_field"]["max_difference_from_read_support_reaction_N"] = float(
                np.max(np.linalg.norm(recovered[fixed]-support[fixed], axis=1)))
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    request = json.loads(args.request.read_text(encoding="utf-8-sig"))
    result = audit(request, args.request.resolve().parent)
    result["request_sha256"] = digest(args.request)
    payload = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(payload + "\n")
    print(f"Audited {result['nodes']} nodes and {result['elements']} Tri6 elements at {result['time_s']:g} s.")
    print(args.output.resolve())


if __name__ == "__main__":
    main()
