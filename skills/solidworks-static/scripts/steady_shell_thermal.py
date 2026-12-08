"""Solve steady planar Tri3/Tri6 conduction with face, vertex and edge heat loads and edge exchange."""
import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass
import hashlib
import io
import json
import math
from pathlib import Path

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import splu

from ambient_radiation import AmbientQuadrature as AmbientEdgeQuadrature, solve_radiation
from triangle_shape import EDGES, shape
from rectangular_point_heat import check_rectangular_field
from thermal_conductivity import ConductivityTable, element_potential_range


UNLISTED = "unlisted_natural"
TRI3_POINTS = ((1 / 3, 1 / 3, 1 / 3),)
TRI6_POINTS = ((2 / 3, 1 / 6, 1 / 6), (1 / 6, 2 / 3, 1 / 6), (1 / 6, 1 / 6, 2 / 3))
CELSIUS_ZERO_K = 273.15
RADIATION_GAUSS_POINTS = 6
CONVECTION_GAUSS_POINTS = 3


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


@dataclass
class Mesh:
    ids: np.ndarray
    xyz: np.ndarray
    xy: np.ndarray
    nodes: np.ndarray
    inverse: np.ndarray
    det: np.ndarray
    plane_error_m: float
    midside_error_m: float | None
    basis_global: np.ndarray
    element_ids: np.ndarray


@dataclass(frozen=True)
class Edge:
    element: int
    local: tuple[int, int]
    mid: int | None

    def ends(self, mesh):
        return mesh.nodes[self.element, self.local]

    def node_rows(self, mesh):
        rows = self.ends(mesh).tolist()
        return rows if self.mid is None else [*rows, self.mid]


def table(raw):
    return csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""))


def load_mesh(nodes_bytes, elements_bytes, tolerance):
    node_rows = table(nodes_bytes)
    require(next(node_rows, None) == ["id", "x_m", "y_m", "z_m"], "Expected id,x_m,y_m,z_m node columns.")
    rows = list(node_rows)
    require(rows and all(len(row) == 4 for row in rows), "Invalid node table width.")
    ids = np.array([int(row[0]) for row in rows])
    xyz = np.array([row[1:] for row in rows], dtype=float)
    require(len(set(ids)) == len(ids) and np.all(ids > 0) and np.isfinite(xyz).all(),
            "Node IDs must be unique and positive and coordinates must be finite.")
    require(len(np.unique(xyz, axis=0)) == len(ids), "Coincident node IDs require a separately verified interface.")

    element_rows = table(elements_bytes)
    header = next(element_rows, [])
    slots = len(header) - 1
    require(slots in (3, 6) and header == ["id", *(f"n{i}" for i in range(1, slots + 1))],
            "Expected id and three or six shell node columns.")
    rows = list(element_rows)
    require(rows and all(len(row) == slots + 1 for row in rows), "Invalid element table width.")
    elements = np.array(rows, dtype=np.int64)
    require(np.all(elements > 0) and len(set(elements[:, 0])) == len(elements)
            and np.all(np.diff(np.sort(elements[:, 1:], axis=1), axis=1) > 0),
            "Element IDs must be unique and positive and each element needs distinct nodes.")
    require(set(elements[:, 1:].flat) == set(ids), "Element connectivity and node table disagree.")
    by_id = {n: i for i, n in enumerate(ids)}
    nodes = np.array([[by_id[n] for n in e] for e in elements[:, 1:]], dtype=int)

    origin, b, c = xyz[nodes[0, :3]]
    u = b - origin
    normal = np.cross(u, c - origin)
    length = np.linalg.norm(normal)
    require(length > tolerance**2, "Degenerate first triangle.")
    normal /= length
    u /= np.linalg.norm(u)
    offsets = xyz - origin
    plane_error = float(abs(offsets @ normal).max())
    require(plane_error <= tolerance, "Mesh is outside a single plane.")
    basis_global = np.column_stack((u, np.cross(normal, u)))
    xy = offsets @ basis_global
    vertices = xy[nodes[:, :3]]
    jacobian = (vertices[:, 1:] - vertices[:, :1]).transpose(0, 2, 1)
    det = np.linalg.det(jacobian)
    require(np.all(abs(det) > tolerance**2), "Degenerate planar triangle.")
    midside_error = None
    if slots == 6:
        # Verify and order the original mid-edge IDs before applying the affine map.
        mids = xyz[nodes[:, 3:]]
        targets = xyz[nodes[:, :3]][:, EDGES].mean(axis=2)
        distances = np.linalg.norm(targets[:, :, None, :] - mids[:, None, :, :], axis=-1)
        order = distances.argmin(axis=2)
        midside_error = float(distances.min(axis=2).max())
        require(midside_error <= tolerance and np.all(np.diff(np.sort(order, axis=1), axis=1) > 0),
                "Tri6 midsides differ from distinct straight-edge midpoints.")
        nodes[:, 3:] = np.take_along_axis(nodes[:, 3:], order, axis=1)
    return Mesh(ids, xyz, xy, nodes, np.linalg.inv(jacobian), det, plane_error, midside_error,
                basis_global, elements[:, 0])


def exterior_edges(mesh):
    incidence = defaultdict(list)
    slots = mesh.nodes.shape[1]
    for e, row in enumerate(mesh.nodes):
        for i, (a, b) in enumerate(EDGES.tolist()):
            edge = Edge(e, (a, b), int(row[3 + i]) if slots == 6 else None)
            incidence[tuple(sorted((row[a], row[b])))].append(edge)
    exterior = []
    for edges in incidence.values():
        require(len(edges) <= 2, "Nonmanifold mesh edge.")
        if len(edges) == 1:
            exterior.append(edges[0])
        else:
            a, b = edges
            require(a.mid == b.mid, "Neighboring Tri6 elements use different midside node IDs.")
            winding_a = (a.ends(mesh)[0] < a.ends(mesh)[1]) == (mesh.det[a.element] > 0)
            winding_b = (b.ends(mesh)[0] < b.ends(mesh)[1]) == (mesh.det[b.element] > 0)
            require(winding_a != winding_b, "Triangles occupy the same side of a shared edge.")
    require(exterior, "Expected at least one exterior shell edge.")
    return exterior


def point(values):
    vector = np.asarray(values, dtype=float)
    require(vector.shape == (3,) and np.isfinite(vector).all(), "Expected a finite global XYZ point in metres.")
    return vector


def segment_edges(start, end, endpoints, tolerance):
    direction = end - start
    length = np.linalg.norm(direction)
    require(length > tolerance, "A CAD boundary segment has zero length.")
    direction /= length
    offsets = endpoints - start
    distances = offsets @ direction
    cross = np.linalg.norm(offsets - distances[..., None] * direction, axis=2)
    match = np.flatnonzero(np.all((cross <= tolerance) & (distances >= -tolerance)
                                  & (distances <= length + tolerance), axis=1))
    require(match.size, "No exterior mesh edge matches the CAD segment.")
    intervals = np.sort(distances[match], axis=1)
    intervals = intervals[np.argsort(intervals[:, 0])]
    require(abs(intervals[0, 0]) <= tolerance and abs(intervals[-1, 1] - length) <= tolerance
            and np.all(abs(intervals[1:, 0] - intervals[:-1, 1]) <= tolerance),
            "Exterior mesh edges do not cover the CAD segment continuously.")
    return match, float(length)


def unique_id(item, collection, kind):
    name = item["id"]
    require(isinstance(name, str) and bool(name.strip()) and name not in collection, f"Duplicate or empty {kind} ID.")
    return name


def finite_number(raw, detail):
    require(type(raw) in (float, int) and math.isfinite(raw), detail)
    return float(raw)


def ambient_radiation(data):
    require(isinstance(data, dict) and {"ambient_temperature_K", "emissivity", "sigma_W_per_m2_K4"} <= data.keys()
            and not (data.keys() - {"ambient_temperature_K", "emissivity", "sigma_W_per_m2_K4", "view_factor"}),
            "Ambient radiation requires absolute kelvin temperature, emissivity and sigma, with unit view factor.")
    ambient = finite_number(data["ambient_temperature_K"], "Ambient temperature must be finite kelvin.")
    emissivity = finite_number(data["emissivity"], "Emissivity must be finite.")
    sigma = finite_number(data["sigma_W_per_m2_K4"], "The Stefan–Boltzmann constant must be finite.")
    view_factor = finite_number(data.get("view_factor", 1), "View factor must be finite.")
    require(ambient >= 0 and 0 <= emissivity <= 1 and sigma > 0 and view_factor == 1,
            "Require nonnegative ambient kelvin, emissivity in [0,1], positive sigma and unit view factor.")
    return {"ambient_temperature_K": ambient, "emissivity": emissivity, "sigma_W_per_m2_K4": sigma,
            "view_factor": view_factor}


def ambient_convection(data, temperature_unit):
    key = f"ambient_temperature_{temperature_unit}"
    require(isinstance(data, dict) and data.keys() == {"h_W_per_m2_K", key},
            f"Convection requires h_W_per_m2_K and {key}.")
    film = finite_number(data["h_W_per_m2_K"], "Convection coefficient must be finite.")
    ambient = finite_number(data[key], f"Convection ambient temperature must be finite in {temperature_unit}.")
    minimum = -CELSIUS_ZERO_K if temperature_unit == "C" else 0.0
    require(film > 0 and ambient >= minimum,
            "Convection requires a positive coefficient and nonnegative absolute ambient temperature.")
    return {"h_W_per_m2_K": film, key: ambient}


def check_boundary_nodes(provided, ids, name):
    if provided is None:
        return False
    require(all(type(i) is int for i in provided) and sorted(provided) == ids,
            f"Saved selection and projected node coverage differ on {name}.")
    return True


def bind_boundary_segment(mesh, exterior, endpoints, covered, item, name, tolerance):
    start, end = map(point, item["ends_m"])
    matched, length = segment_edges(start, end, endpoints, tolerance)
    require(covered.isdisjoint(matched), f"Boundary segments overlap on {name}.")
    covered.update(matched)
    edges = [exterior[i] for i in matched]
    nodes = {row for edge in edges for row in edge.node_rows(mesh)}
    ids = sorted(int(mesh.ids[row]) for row in nodes)
    report = {"ends_m": [start.tolist(), end.tolist()], "length_m": length,
              "mesh_edges": len(edges), "node_ids": ids,
              "native_node_ids_checked": check_boundary_nodes(item.get("native_node_ids"), ids, name)}
    return edges, nodes, report


def select_boundary(mesh, request, tolerance, temperature_unit="C"):
    exterior = exterior_edges(mesh)
    endpoints = mesh.xyz[np.array([e.ends(mesh) for e in exterior])]
    groups, cover = {}, {}
    covered = set()
    prescriptions = defaultdict(dict)
    natural = set()
    temperature_key = f"temperature_{temperature_unit}"
    other_key = "temperature_K" if temperature_unit == "C" else "temperature_C"
    for item in request["boundaries"]:
        name = unique_id(item, groups, "boundary")
        require(name != UNLISTED, "Choose a non-reserved boundary ID.")
        radiating = "radiation_to_ambient" in item
        convecting = "convection_to_ambient" in item
        has_flux = "inward_heat_flux_W_per_m2" in item
        has_edge_load = radiating or convecting or has_flux
        require(other_key not in item and (temperature_key in item or has_edge_load),
                f"Boundary {name} requires a temperature, heat flux, convection or radiation law with consistent units.")
        raw_temperature = item.get(temperature_key)
        if "segments" in item:
            segments = item["segments"]
            require("ends_m" not in item and (raw_temperature is not None or has_edge_load)
                    and isinstance(segments, list) and bool(segments)
                    and all(isinstance(s, dict) and s.keys() <= {"ends_m", "native_node_ids"} and "ends_m" in s
                            for s in segments),
                    f"Boundary {name} segments require a common boundary law and individual endpoints.")
            bound = [bind_boundary_segment(mesh, exterior, endpoints, covered, segment, name, tolerance)
                     for segment in segments]
            edges = [edge for segment, _, _ in bound for edge in segment]
            nodes = set().union(*(rows for _, rows, _ in bound))
            reports = [report for _, _, report in bound]
            ids = sorted(int(mesh.ids[row]) for row in nodes)
            checked_union = check_boundary_nodes(item.get("native_node_ids"), ids, name)
            cover[name] = {"segments": reports, "length_m": math.fsum(report["length_m"] for report in reports),
                           "mesh_edges": len(edges), "node_ids": ids, "native_union_node_ids_checked": checked_union,
                           "native_node_ids_checked": checked_union or all(r["native_node_ids_checked"] for r in reports)}
        else:
            edges, nodes, cover[name] = bind_boundary_segment(mesh, exterior, endpoints, covered, item, name, tolerance)
        cover[name][temperature_key] = raw_temperature
        if has_flux:
            require(raw_temperature is None, f"The same edge cannot prescribe temperature and heat flux: {name}.")
            cover[name]["inward_heat_flux_W_per_m2"] = finite_number(item["inward_heat_flux_W_per_m2"],
                                                                    "Edge heat flux must be finite in W/m².")
        if radiating:
            require(raw_temperature is None, f"The same edge cannot prescribe temperature and radiation: {name}.")
            cover[name]["radiation_to_ambient"] = ambient_radiation(item["radiation_to_ambient"])
        if convecting:
            require(raw_temperature is None, f"The same edge cannot prescribe temperature and convection: {name}.")
            cover[name]["convection_to_ambient"] = ambient_convection(item["convection_to_ambient"], temperature_unit)
        if raw_temperature is not None:
            value = finite_number(raw_temperature, f"Prescribed temperatures must be finite values in {temperature_unit}.")
            for r in nodes:
                prescriptions[r][name] = value
        elif not has_edge_load:
            natural.update(nodes)
        groups[name] = edges
    remaining = [edge for i, edge in enumerate(exterior) if i not in covered]
    require(not remaining or not request.get("require_complete_boundary", False),
            "The requested CAD boundary inventory leaves exterior edges uncovered.")
    if remaining:
        groups[UNLISTED] = remaining
        natural.update(r for edge in remaining for r in edge.node_rows(mesh))
    return groups, cover, prescriptions, natural


def sheet_conductance(mesh, request, thickness):
    scalar_key = "conductivity_W_per_m_K"
    axes_key = "orthotropic_conductivity"
    require((scalar_key in request) != (axes_key in request), "Specify isotropic or in-plane orthotropic conductivity.")
    if scalar_key in request:
        k = finite_number(request[scalar_key], "Conductivity must be a finite number.")
        kt = k * thickness
        require(k > 0 and 0 < kt < math.inf, "Conductivity and sheet conductance must be positive and finite.")
        return kt, {scalar_key: k, "thickness_m": thickness, "sheet_conductance_W_per_K": kt}

    material = request[axes_key]
    require(isinstance(material, dict) and material.keys() == {"principal_W_per_m_K", "axes_global"}
            and len(material["principal_W_per_m_K"]) == len(material["axes_global"]) == 2,
            "In-plane orthotropy requires two principal conductivities and their global axes.")
    k = np.array([finite_number(value, "Principal conductivity must be finite.")
                  for value in material["principal_W_per_m_K"]])
    axes = np.array([point(axis) for axis in material["axes_global"]])
    lengths = np.linalg.norm(axes, axis=1)
    require(np.all(np.isfinite(lengths) & (lengths > 0)), "Material axes must be nonzero directions.")
    axes /= lengths[:, None]
    local = axes @ mesh.basis_global
    require(np.allclose(local @ local.T, np.eye(2), rtol=0, atol=1e-8) and
            np.allclose(local @ mesh.basis_global.T, axes, rtol=0, atol=1e-8),
            "Material axes must be mutually orthogonal and lie in the shell plane.")
    kt = k * thickness
    require(np.all((kt > 0) & np.isfinite(kt)), "Principal sheet conductances must be positive and finite.")
    tensor = local.T @ (kt[:, None] * local)
    return tensor, {
        axes_key: {"principal_W_per_m_K": k.tolist(), "axes_global": axes.tolist()}, "thickness_m": thickness,
        "sheet_conductance_tensor_W_per_K": tensor.tolist(), "tensor_basis_global": mesh.basis_global.T.tolist(),
    }


def stiffness(mesh, kt):
    nodes = mesh.nodes
    count, slots = nodes.shape
    quad = TRI3_POINTS if slots == 3 else TRI6_POINTS
    weights = (abs(mesh.det) / (2 * len(quad)))[:, None, None]
    local = np.zeros((count, slots, slots))
    for bary in quad:
        _, derivative = shape(np.asarray(bary), slots)
        grad = derivative @ mesh.inverse
        if np.isscalar(kt):
            local += (kt * weights) * (grad @ grad.transpose(0, 2, 1))
        else:
            local += weights * ((grad @ kt) @ grad.transpose(0, 2, 1))
    rows = np.repeat(nodes, slots, axis=1).ravel()
    cols = np.tile(nodes, (1, slots)).ravel()
    return coo_matrix((local.ravel(), (rows, cols)), shape=(len(mesh.ids), len(mesh.ids))).tocsc()


def ensure_anchored(mesh, anchors):
    nodes = mesh.nodes
    source = np.repeat(nodes[:, 0], nodes.shape[1] - 1)
    target = nodes[:, 1:].ravel()
    graph = coo_matrix((np.ones(len(target)), (source, target)), shape=(len(mesh.ids), len(mesh.ids))).tocsr()
    count, components = connected_components(graph, directed=False)
    require(len(set(components[anchors])) == count,
            "Each disconnected shell component needs a prescribed node or a positive convection boundary.")


def face_heat_load(mesh, sources, thickness, tolerance, source_weights=None):
    load = np.zeros(len(mesh.ids))
    if not sources:
        return load, {}
    by_id = {int(i): r for r, i in enumerate(mesh.element_ids)}
    areas = abs(mesh.det) / 2
    # Exact integral of each nodal basis function divided by the element volume.
    # An affine Tri6 has zero vertex integrals and equal midside integrals.
    fractions = np.ones(mesh.nodes.shape[1])
    if len(fractions) == 6:
        fractions[:3] = 0.
    fractions /= 3
    covered, report = set(), {}
    for source in sources:
        name = unique_id(source, report, "heat source")
        ids = source["element_ids"]
        require(isinstance(ids, list) and ids and all(type(i) is int and i in by_id for i in ids)
                and len(set(ids)) == len(ids) and covered.isdisjoint(ids),
                f"Heat source {name} requires unique, known, non-overlapping mesh element IDs.")
        covered.update(ids)
        selected = np.array([by_id[i] for i in sorted(ids)])
        connectivity = mesh.nodes[selected]
        nodes = sorted({int(mesh.ids[r]) for r in connectivity.flat})
        native = source.get("native_node_ids")
        if native is not None:
            require(all(type(i) is int for i in native) and sorted(native) == nodes,
                    f"Heat source {name} differs from the native face node set.")
        area = math.fsum(areas[selected])
        cad_area = None
        if "area_m2" in source:
            expected = finite_number(source["area_m2"], f"Heat source {name} needs a finite CAD area.")
            require(expected > 0 and math.isclose(expected, area, rel_tol=1e-6, abs_tol=tolerance**2),
                    f"Heat source {name} differs from the CAD face area.")
            cad_area = expected
        volume = thickness * area
        require(math.isfinite(volume) and volume > 0, f"Heat source {name} needs a positive finite shell volume.")
        key = "power_W"
        density_key = "volumetric_power_W_per_m3"
        require((key in source) != (density_key in source),
                f"Heat source {name} requires a regional power or a volumetric generation rate.")
        if key in source:
            power = finite_number(source[key], f"Heat source {name} needs a finite regional power.")
            density = power / volume
        else:
            density = finite_number(source[density_key], f"Heat source {name} needs a finite volumetric rate.")
            power = density * volume
        require(math.isfinite(power) and math.isfinite(density), f"Heat source {name} overflows the integrated load.")
        volume_integrals = (thickness * areas[selected, None]) * fractions
        element_load = density * volume_integrals
        np.add.at(load, connectivity, element_load)
        report[name] = {"area_m2": area, "volume_m3": volume, key: power, density_key: density,
                        "element_count": len(ids), "native_node_ids_checked": native is not None,
                        "shape_integral_fractions": fractions.tolist(), "assembled_power_W": math.fsum(element_load.flat)}
        if cad_area is not None:
            cad_volume = thickness * cad_area
            report[name]["cad_area_m2"] = cad_area
            report[name]["cad_volume_m3"] = cad_volume
            if key in source:
                report[name]["cad_equivalent_volumetric_power_W_per_m3"] = power / cad_volume
        if source_weights is not None:
            for element_id, rows, integrals, weights in zip(mesh.element_ids[selected], connectivity,
                                                             volume_integrals, element_load):
                source_weights.extend((name, int(element_id), i, int(mesh.ids[row]), float(integral), float(weight))
                                      for i, (row, integral, weight) in enumerate(zip(rows, integrals, weights), start=1))
    return load, report


def add_vertex_power(mesh, sources, forcing, tolerance):
    """Bind each selected CAD vertex to its one reopened corner node and add its total power once."""
    rows, report = {}, {}
    for source in sources:
        name = unique_id(source, rows, "vertex heat source")
        require(source.keys() == {"id", "xyz_m", "native_node_ids", "power_W"},
                f"Vertex source {name} needs a CAD point, its selected node and integrated power.")
        xyz = point(source["xyz_m"])
        distances = np.linalg.norm(mesh.xyz - xyz, axis=1)
        matches = np.flatnonzero(distances <= tolerance)
        require(len(matches) == 1, f"Vertex source {name} must coincide with one mesh node.")
        row = int(matches[0])
        native_ids = source["native_node_ids"]
        require(isinstance(native_ids, list) and len(native_ids) == 1 and type(native_ids[0]) is int
                and native_ids[0] == mesh.ids[row], f"Vertex source {name} differs from the saved vertex node selection.")
        corners = mesh.nodes[:, :3]
        incident = np.any(corners == row, axis=1)
        require(incident.any(), f"Vertex source {name} must use a triangle corner.")
        neighbors = np.setdiff1d(corners[incident], row)
        node_distances = np.linalg.norm(mesh.xyz - mesh.xyz[row], axis=1)
        power = finite_number(source["power_W"], "Vertex power must be finite watts.")
        forcing[row] += power
        rows[name] = row
        report[name] = {"node_id": int(mesh.ids[row]), "xyz_m": mesh.xyz[row].tolist(), "cad_xyz_m": xyz.tolist(),
                        "power_W": power, "incident_element_ids": mesh.element_ids[incident].tolist(),
                        "incident_area_m2": float(abs(mesh.det[incident]).sum()/2),
                        "nearest_other_node_m": float(np.delete(node_distances, row).min()),
                        "adjacent_corner_edge_range_m": [float(node_distances[neighbors].min()),
                                                         float(node_distances[neighbors].max())]}
    return rows, report


def corner_scenarios(mesh, prescriptions, request, temperature_unit="C"):
    assignment_key = f"assignments_{temperature_unit}"
    conflicts = {str(mesh.ids[r]): {"xyz_m": mesh.xyz[r].tolist(), f"prescribed_{temperature_unit}": values}
                 for r, values in prescriptions.items() if len(set(values.values())) > 1}
    cases = request.get("corner_cases", [{"id": "default", assignment_key: {}}])
    require(cases, "Specify at least one corner scenario.")
    result = {}
    for case in cases:
        name = unique_id(case, result, "corner case")
        assignments = case[assignment_key]
        require(set(assignments) == set(conflicts),
                f"Each scenario must explicitly resolve exactly the conflicting node IDs {sorted(conflicts)}.")
        result[name] = {i: finite_number(value, f"Corner temperatures must be finite values in {temperature_unit}.")
                        for i, value in assignments.items()}
    return conflicts, result


def edge_shape(mesh, edge, station):
    bary = np.zeros(3)
    bary[list(edge.local)] = [1 - station, station]
    return shape(bary, mesh.nodes.shape[1])


def probe_location(probe, boundary, cover):
    if "distance_from_start_m" not in probe:
        return point(probe["xyz_m"]), {}
    require("xyz_m" not in probe and cover is not None and "ends_m" in cover.get(boundary, {}),
            "A distance probe requires a single named CAD segment and no xyz_m.")
    segment = cover[boundary]
    distance = finite_number(probe["distance_from_start_m"], "Boundary distance must be finite metres.")
    require(0 <= distance <= segment["length_m"], "Probe distance is outside the named CAD segment.")
    start, end = np.asarray(segment["ends_m"])
    location = start + (end - start) * (distance / segment["length_m"])
    return location, {"distance_from_start_m": distance, "cad_ends_m": segment["ends_m"]}


def sampling_points(mesh, groups, probes, tolerance, cover=None):
    samples = {}
    for probe in probes:
        name = unique_id(probe, samples, "probe")
        boundary = probe.get("boundary_id")
        mode = probe.get("sampling")
        location, station = probe_location(probe, boundary, cover)
        if mode == "element_shape":
            require(boundary is None, f"Probe {name} element_shape sampling requires no boundary_id.")
            samples[name] = interpolate_element_probe(mesh, name, location, tolerance)
            continue
        require(mode is None or (mode == "edge_shape" and boundary is not None),
                f"Probe {name} edge_shape sampling requires a boundary_id.")
        match = np.flatnonzero(np.linalg.norm(mesh.xyz - location, axis=1) <= tolerance)
        if boundary is not None:
            require(boundary in groups, f"Probe {name} refers to an unknown boundary.")
            edges = groups[boundary]
            rows = {row for edge in edges for row in edge.node_rows(mesh)}
            match = [row for row in match if row in rows]
            require(len(match) <= 1, f"Probe {name} matches more than one boundary node.")
            if not len(match) or mode == "edge_shape":
                node_rows, weights, metadata = interpolate_edge_probe(mesh, edges, boundary, name, location, tolerance)
                samples[name] = (node_rows, weights, {**metadata, **station})
                continue
        require(len(match) == 1, f"Probe {name} needs a uniquely located native mesh node.")
        row = int(match[0])
        metadata = {"node_id": int(mesh.ids[row]), "xyz_m": mesh.xyz[row].tolist()}
        if boundary is not None:
            metadata.update(boundary_id=boundary, sampling="native_node", requested_xyz_m=location.tolist(),
                            distance_to_requested_m=float(np.linalg.norm(mesh.xyz[row] - location)), **station)
        samples[name] = ([row], [1.0], metadata)
    return samples


def interpolate_element_probe(mesh, name, location, tolerance):
    offset = location - mesh.xyz[mesh.nodes[0, 0]]
    local = offset @ mesh.basis_global
    require(np.linalg.norm(offset - mesh.basis_global @ local) <= tolerance,
            f"Probe {name} is outside the shell plane.")
    origins = mesh.xy[mesh.nodes[:, 0]]
    weights_local = (mesh.inverse @ (local - origins)[..., None])[..., 0]
    bary = np.column_stack((1 - weights_local.sum(axis=1), weights_local))
    roundoff = 1e-10
    hits = np.flatnonzero(np.all(bary >= -roundoff, axis=1))
    require(hits.size, f"Probe {name} is outside the shell mesh.")
    if hits.size > 1:
        supports = {tuple(sorted(mesh.nodes[e, :3][bary[e] > roundoff])) for e in hits}
        require(len(supports) == 1 and len(next(iter(supports))) < 3,
                f"Probe {name} has overlapping, nonconforming candidate elements.")
    # A conforming shared edge or vertex gives the same trace from either element.
    element = hits[np.argmin(mesh.element_ids[hits])]
    coordinates = np.maximum(bary[element], 0.)
    coordinates /= coordinates.sum()
    rows = mesh.nodes[element]
    weights, _ = shape(coordinates, len(rows))
    actual = weights @ mesh.xyz[rows]
    distance = float(np.linalg.norm(actual - location))
    require(distance <= tolerance, f"Probe {name} reconstruction exceeds the mesh coordinate tolerance.")
    return rows, weights, {
        "sampling": "element_shape", "requested_xyz_m": location.tolist(), "xyz_m": actual.tolist(),
        "reconstruction_error_m": distance, "element_id": int(mesh.element_ids[element]),
        "containing_element_ids": sorted(int(mesh.element_ids[i]) for i in hits),
        "element_node_ids": mesh.ids[rows].tolist(), "corner_barycentrics": coordinates.tolist(),
        "shape_weights": weights.tolist(),
    }


def interpolate_edge_probe(mesh, edges, boundary, name, point_m, tolerance):
    endpoints = mesh.xyz[np.array([edge.ends(mesh) for edge in edges])]
    vectors = endpoints[:, 1] - endpoints[:, 0]
    offsets = point_m - endpoints[:, 0]
    fractions = np.einsum("ij,ij->i", offsets, vectors) / np.einsum("ij,ij->i", vectors, vectors)
    clamped = np.clip(fractions, 0, 1)
    projected = endpoints[:, 0] + vectors * clamped[:, None]
    matches = np.flatnonzero(np.linalg.norm(point_m - projected, axis=1) <= tolerance)
    # Prefer the containing segment over a neighbour whose clipped endpoint is within CAD tolerance.
    inside = matches[(fractions[matches] >= 0) & (fractions[matches] <= 1)]
    if inside.size:
        matches = inside
    if matches.size > 1:
        common = set.intersection(*(set(edges[i].ends(mesh)) for i in matches))
        require(len(common) == 1 and np.allclose(projected[matches], mesh.xyz[common.pop()], rtol=0,
                                                atol=16*np.finfo(float).eps*max(1., abs(point_m).max())),
                f"Probe {name} needs one geometrically matched segment on {boundary}.")
    require(matches.size, f"Probe {name} needs one geometrically matched segment on {boundary}.")
    index = min(matches, key=lambda i: mesh.element_ids[edges[i].element])
    edge = edges[index]
    rows = edge.node_rows(mesh)
    weights, _ = edge_shape(mesh, edge, clamped[index])
    local = list(edge.local)
    if edge.mid is not None:
        local.append(int(np.flatnonzero(mesh.nodes[edge.element] == edge.mid)[0]))
    trace_weights = weights[local]
    return rows, trace_weights, {
        "boundary_id": boundary, "sampling": "edge_shape", "xyz_m": projected[index].tolist(),
        "requested_xyz_m": point_m.tolist(), "element_id": int(mesh.element_ids[edge.element]),
        "segment_node_ids": mesh.ids[rows].tolist(), "shape_weights": trace_weights.tolist(),
        "segment_fraction": float(clamped[index]), "distance_to_requested_m": float(np.linalg.norm(point_m - projected[index])),
    }


def boundary_outflow(mesh, groups, temperatures, kt):
    flows = {}
    for group, edges in groups.items():
        contributions = []
        for edge in edges:
            e = edge.element
            xy = mesh.xy[mesh.nodes[e, :3]]
            a, b = xy[list(edge.local)]
            v = b - a
            normal_times_length = np.array([v[1], -v[0]]) * np.sign(mesh.det[e])
            _, derivative = edge_shape(mesh, edge, .5)
            grad = temperatures[mesh.nodes[e]] @ (derivative @ mesh.inverse[e])
            # The straight-edge Fourier normal flux is affine for Tri6 and constant for Tri3.
            conducted = kt * grad if np.isscalar(kt) else grad @ kt
            contributions.append(float(-conducted @ normal_times_length))
        flows[group] = math.fsum(contributions)
    return flows


def build_ambient_quadrature(mesh, groups, environments, thickness, points_per_segment):
    if not environments:
        return None
    points, weights = np.polynomial.legendre.leggauss(points_per_segment)
    slots = mesh.nodes.shape[1]
    rows, columns, values = [], [], []
    area, coefficients, ambient = [], [], []
    slices = {}
    for name, (factor, temperature) in environments.items():
        first = len(area)
        for edge in groups[name]:
            endpoints = mesh.xyz[edge.ends(mesh)]
            half_length = np.linalg.norm(endpoints[1] - endpoints[0]) / 2
            for point, weight in zip(points, weights):
                basis, _ = edge_shape(mesh, edge, (1 + point) / 2)
                rows.extend([len(area)] * slots)
                columns.extend(mesh.nodes[edge.element])
                values.extend(basis)
                area_weight = thickness * half_length * weight
                area.append(area_weight)
                coefficients.append(area_weight * factor)
                ambient.append(temperature)
        slices[name] = slice(first, len(area))
    basis = coo_matrix((values, (rows, columns)), shape=(len(area), len(mesh.ids))).tocsr()
    basis.eliminate_zeros()
    return AmbientEdgeQuadrature(basis, np.array(area), np.array(coefficients), np.array(ambient), slices)


def radiation_balance(quadrature, powers, edge_K, flows, balance):
    report = {}
    for name, group in quadrature.groups.items():
        weights = quadrature.area_weights_m2[group]
        area = math.fsum(weights)
        outward = math.fsum(powers[group])
        report[name] = {"radiating_area_m2": area, "outward_W": outward, "mean_outward_W_per_m2": outward / area,
                        "length_weighted_mean_temperature_K": float(weights @ edge_K[group]) / area,
                        "fourier_minus_radiation_W": flows[name] - outward}
    radiant_in = -math.fsum(powers[powers < 0])
    radiant_out = math.fsum(powers[powers > 0])
    net_radiation = math.fsum(powers)
    imbalance = balance["prescribed_net_W"] - net_radiation
    scale = max(balance["supplied_W"] + radiant_in, balance["removed_W"] + radiant_out)
    balance.update(radiation_net_out_W=net_radiation, prescribed_minus_radiation_W=imbalance,
                   relative_closure=abs(imbalance) / scale if scale else 0.0)
    return report


def convection_balance(quadrature, powers, edge_temperature, flows, temperature_unit, cover):
    def exchange(group):
        weights = quadrature.area_weights_m2[group]
        area = math.fsum(weights)
        return {"convecting_area_m2": area, "outward_W": math.fsum(powers[group]),
                f"length_weighted_mean_temperature_{temperature_unit}": float(weights @ edge_temperature[group]) / area}

    report = {}
    for name, group in quadrature.groups.items():
        row = exchange(group)
        row["fourier_minus_convection_W"] = flows[name] - row["outward_W"]
        if "segments" in cover[name]:
            start = group.start
            row["segments"] = []
            for segment in cover[name]["segments"]:
                end = start + CONVECTION_GAUSS_POINTS * segment["mesh_edges"]
                row["segments"].append({"ends_m": segment["ends_m"], **exchange(slice(start, end))})
                start = end
        report[name] = row
    return report


def fixed_convection_rows(mesh, quadrature, powers, fixed, prescriptions, residual, boundaries):
    """Expose the consistent film rows included in full prescribed-temperature reactions."""
    contributions = []
    for name, group in quadrature.groups.items():
        basis = quadrature.basis[group]
        shared = np.intersect1d(basis.indices, fixed)
        rows = []
        boundaries[name]["prescribed_node_rows"] = rows
        if not shared.size:
            continue
        test = basis[:, shared].T
        coefficients = quadrature.coefficients[group]
        film_matrix = (test @ basis.multiply(coefficients[:, None])).tocsr()
        film_matrix.sort_indices()
        areas = test @ quadrature.area_weights_m2[group]
        ambient_load = test @ (coefficients * quadrature.ambient[group])
        outward = test @ powers[group]
        for j, node in enumerate(shared):
            start, end = film_matrix.indptr[j:j+2]
            support = slice(start, end)
            rows.append({"node_id": int(mesh.ids[node]), "prescribed_boundaries": sorted(prescriptions[node]),
                         "integral_N_dA_m2": float(areas[j]), "coupled_node_ids": mesh.ids[film_matrix.indices[support]].tolist(),
                         "robin_row_W_per_K": film_matrix.data[support].tolist(), "ambient_load_W": float(ambient_load[j]),
                         "convection_outward_W": float(outward[j]), "total_prescribed_reaction_W": float(residual[node])})
        contributions.extend(outward)
    return math.fsum(contributions)


def add_edge_heat_flux(mesh, groups, cover, thickness, forcing):
    """Integrate uniform inward flux on the exposed shell-edge area using the native edge basis."""
    report = {}
    for name, boundary in cover.items():
        if "inward_heat_flux_W_per_m2" not in boundary:
            continue
        rows = np.array([edge.node_rows(mesh) for edge in groups[name]])
        areas = thickness * np.linalg.norm(mesh.xyz[rows[:, 1]] - mesh.xyz[rows[:, 0]], axis=1)
        powers = areas * boundary["inward_heat_flux_W_per_m2"]
        # node_rows gives the two ends followed by the midside, when present.
        weights = np.array([.5, .5] if rows.shape[1] == 2 else [1/6, 1/6, 2/3])
        ids, indices = np.unique(rows.ravel(), return_inverse=True)
        nodal = np.bincount(indices, weights=(powers[:, None] * weights).ravel())
        forcing[ids] += nodal
        report[name] = {"loaded_area_m2": math.fsum(areas), "inward_W": math.fsum(powers),
                        "node_ids": mesh.ids[ids].tolist(), "consistent_nodal_input_W": nodal.tolist()}
    return report


def combined_balance(balance, sources, convection_powers, radiation_powers, vertex_powers=(), edge_inputs=()):
    total_sources = [*sources, *vertex_powers]
    outward = np.r_[-np.asarray(total_sources), -np.asarray(edge_inputs), convection_powers, radiation_powers]
    source_net = math.fsum(total_sources)
    convection_net = math.fsum(convection_powers)
    edge_net = math.fsum(edge_inputs)
    net = balance["prescribed_net_W"] + edge_net + source_net - convection_net - math.fsum(radiation_powers)
    scale = max(balance["supplied_W"] - math.fsum(outward[outward < 0]),
                balance["removed_W"] + math.fsum(outward[outward > 0]))
    balance.update(volumetric_source_net_W=math.fsum(sources), convection_net_out_W=convection_net,
                   generation_plus_prescribed_minus_ambient_W=net,
                   relative_closure=abs(net) / scale if scale else 0.0)
    if edge_inputs:
        balance.update(edge_heat_input_net_W=edge_net, total_heat_imbalance_W=net)
    if vertex_powers:
        balance.update(vertex_source_net_W=math.fsum(vertex_powers), total_generation_W=source_net)


def heat_balance(mesh, residual, fixed, free, natural_free, prescriptions):
    q = residual[fixed]
    supplied = float(q[q > 0].sum())
    removed = float(-q[q < 0].sum())
    net = math.fsum(q)
    exclusive = defaultdict(list)
    shared = []
    for r in fixed:
        groups = sorted(prescriptions[r])
        if len(groups) == 1:
            exclusive[groups[0]].append(residual[r])
        else:
            shared.append({"node_id": int(mesh.ids[r]), "boundaries": groups, "reaction_W": float(residual[r])})
    return {
        "reaction_sign": "positive heat into the shell",
        "supplied_W": supplied, "removed_W": removed, "prescribed_net_W": net,
        "relative_closure": abs(net) / max(supplied, removed) if max(supplied, removed) else 0.0,
        "max_abs_free_node_residual_W": float(abs(residual[free]).max(initial=0)),
        "max_abs_free_natural_node_residual_W": float(abs(residual[natural_free]).max(initial=0)),
        "exclusive_boundary_reactions_W": {k: math.fsum(v) for k, v in exclusive.items()},
        "shared_boundary_node_reactions": shared,
    }


def solve_kirchhoff_exchange(matrix, forcing, theta, free, curve, offset, kelvin_shift, convection, radiation):
    exchanges=[("convection",convection),("radiation",radiation)]
    exchanges=[(kind,quadrature,quadrature.basis[:,free]) for kind,quadrature in exchanges if quadrature is not None]
    interior=matrix[free][:,free]

    def residual(field):
        conduction=matrix@field
        total=conduction-forcing
        scale=max(np.linalg.norm(conduction,np.inf),np.linalg.norm(forcing,np.inf))
        states={}
        valid=True
        for kind,quadrature,basis in exchanges:
            u=quadrature.basis@field+offset
            # Use the endpoint tangent on Newton trials and check the accepted polynomial against the table.
            limited=np.clip(u,curve.u[0],curve.u[-1])
            temperature=curve.temperature(limited)
            k=np.interp(temperature,curve.t,curve.k)
            temperature=temperature+(u-limited)/k
            kelvin=temperature+kelvin_shift
            ambient=quadrature.ambient
            valid &= bool(np.isfinite(temperature).all() and np.all(kelvin>=0))
            if kind=="convection":
                power=quadrature.coefficients*(temperature-ambient)
                derivative=quadrature.coefficients/k
                reported_temperature=temperature
            else:
                power=quadrature.coefficients*(kelvin-ambient)*(kelvin+ambient)*(kelvin**2+ambient**2)
                derivative=4*quadrature.coefficients*kelvin**3/k
                reported_temperature=kelvin
            nodal=quadrature.basis.T@power
            total=total+nodal
            scale=max(scale,np.linalg.norm(nodal,np.inf))
            states[kind]=(power,reported_temperature,derivative,basis)
        norm=float(np.abs(total[free]).max(initial=0.))
        return total,states,norm,float(1e-12+1e-11*scale),valid and bool(np.isfinite(total).all())

    for iteration in range(45):
        total,states,error,limit,valid=residual(theta)
        require(valid,"Ambient exchange reached an invalid absolute temperature.")
        if error<=limit:
            return theta,total,states,{"iterations":iteration,"free_node_residual_limit_W":limit}
        tangent=interior
        for _,_,derivative,basis in states.values():
            tangent=tangent+basis.T@basis.multiply(derivative[:,None])
        update=splu(tangent.tocsc()).solve(-total[free])
        for reduction in range(20):
            trial=theta.copy()
            trial[free]+=update*0.5**reduction
            _,_,trial_error,_,trial_valid=residual(trial)
            if trial_valid and trial_error<error:
                theta=trial
                break
        else:
            raise ValueError("Kirchhoff ambient exchange Newton step could not decrease the free residual.")
    raise ValueError("Kirchhoff ambient exchange did not converge.")


def solve(nodes_bytes, elements_bytes, request, *, source_weights=None):
    """Return the thermal report and one nodal table per explicit corner assignment."""
    thickness = finite_number(request["thickness_m"], "Shell thickness must be a finite number.")
    tolerance = finite_number(request.get("geometry_tolerance_m", 3e-7), "Geometry tolerance must be finite.")
    require(thickness > 0 and tolerance > 0, "Thickness and geometry tolerance must be positive.")
    temperature_unit = request.get("temperature_unit", "C")
    require(temperature_unit in ("C", "K"), "temperature_unit must be C or K.")
    mesh = load_mesh(nodes_bytes, elements_bytes, tolerance)
    curve = None
    if "conductivity_table" in request:
        require(not ({"conductivity_W_per_m_K", "orthotropic_conductivity"} & request.keys()),
                "Specify one isotropic conductivity table for the Kirchhoff solve.")
        require("rectangular_point_reference" not in request,
                "The rectangular Green function requires temperature-independent conductivity.")
        curve = ConductivityTable(request["conductivity_table"], temperature_unit)
        kt = thickness  # In U, -div(thickness * grad U) equals the sheet heat generation.
        material = {"thickness_m": thickness, "conductivity_table": request["conductivity_table"],
                    "conductivity_unit": "W/(m K)", "interpolation": "piecewise_linear"}
    else:
        kt, material = sheet_conductance(mesh, request, thickness)
    groups, cover, prescriptions, natural = select_boundary(mesh, request, tolerance, temperature_unit)
    conflicts, cases = corner_scenarios(mesh, prescriptions, request, temperature_unit)
    probes = sampling_points(mesh, groups, request.get("probes", []), tolerance, cover)
    forcing, source_report = face_heat_load(mesh, request.get("heat_sources", []), thickness, tolerance, source_weights)
    vertex_rows, vertices = add_vertex_power(mesh, request.get("vertex_heat_sources", []), forcing, tolerance)
    edge_flux = add_edge_heat_flux(mesh, groups, cover, thickness, forcing)

    convecting = {name: (bc["h_W_per_m2_K"], bc[f"ambient_temperature_{temperature_unit}"])
                  for name, row in cover.items() if (bc := row.get("convection_to_ambient")) is not None}
    radiating = {name: (bc["emissivity"] * bc["sigma_W_per_m2_K4"], bc["ambient_temperature_K"])
                 for name, row in cover.items() if (bc := row.get("radiation_to_ambient")) is not None}
    convection = build_ambient_quadrature(mesh, groups, convecting, thickness, CONVECTION_GAUSS_POINTS)
    radiation = build_ambient_quadrature(mesh, groups, radiating, thickness, RADIATION_GAUSS_POINTS)
    nonlinear_exchange = curve is not None and (convection is not None or radiation is not None)
    require(prescriptions or convection is not None,
            "At least one prescribed temperature or positive convection boundary is required.")

    fixed = np.array(sorted(prescriptions), dtype=int)
    free = np.setdiff1d(np.arange(len(mesh.ids)), fixed, assume_unique=True)
    natural_free = np.array(sorted(natural - set(fixed)), dtype=int)
    anchors = fixed if convection is None else np.union1d(fixed, convection.basis.indices)
    ensure_anchored(mesh, anchors)
    matrix = stiffness(mesh, kt)
    # Offset by a known temperature so an exactly uniform field gives exact zero heat.
    base = np.array([next(iter(prescriptions[r].values())) for r in fixed])
    offset = base.min() if fixed.size else convection.ambient.min()
    if curve is not None and not fixed.size:
        offset=float(np.clip(offset,curve.t[0],curve.t[-1]))
    potential_offset = float(curve.potential(offset)) if curve is not None else 0.
    kelvin_offset = offset + (CELSIUS_ZERO_K if temperature_unit == "C" else 0.0)
    if convection is not None and not nonlinear_exchange:
        basis = convection.basis
        matrix += (basis.T @ basis.multiply(convection.coefficients[:, None])).tocsc()
        forcing += basis.T @ (convection.coefficients * (convection.ambient - offset))
    coupling = matrix[free][:, fixed]
    factor = splu(matrix[free][:, free]) if free.size and not nonlinear_exchange else None
    output = {}
    fields = {}
    for name, assignments in cases.items():
        theta = np.zeros(len(mesh.ids))
        prescribed = np.array([assignments.get(str(mesh.ids[r]), value) for r, value in zip(fixed, base)])
        theta[fixed] = prescribed - offset if curve is None else curve.potential(prescribed) - potential_offset
        if radiation is not None or convection is not None or temperature_unit == "K":
            require(np.all(prescribed + (CELSIUS_ZERO_K if temperature_unit == "C" else 0.) >= 0),
                    "Prescribed absolute temperatures must be nonnegative.")
        if factor is not None:
            theta[free] = factor.solve(forcing[free] - coupling @ theta[fixed])
        exchange={}
        radiant_powers = np.array([])
        if nonlinear_exchange:
            theta,residual,exchange,convergence=solve_kirchhoff_exchange(
                matrix,forcing,theta,free,curve,potential_offset,kelvin_offset-offset,convection,radiation)
            if radiation is not None:
                radiant_powers,edge_K,_,_=exchange["radiation"]
        elif radiation is None:
            residual = matrix @ theta - forcing
        else:
            theta, residual, radiant_powers, edge_K, convergence = solve_radiation(
                matrix, forcing, theta, fixed, free, kelvin_offset, radiation)
        if curve is None:
            temperature = theta + offset
            probe_values = {tag: {**metadata, f"temperature_{temperature_unit}": float(weights @ temperature[rows])}
                            for tag, (rows, weights, metadata) in probes.items()}
        else:
            temperature = curve.temperature(theta + potential_offset)
            potential_range = element_potential_range(theta, mesh.nodes)
            continuous_range = curve.temperature(potential_range + potential_offset)
            probe_values = {}
            for tag, (rows, weights, metadata) in probes.items():
                u = float(weights @ theta[rows])
                probe_values[tag] = {**metadata, "potential_above_base_W_per_m": u,
                                     f"temperature_{temperature_unit}": float(curve.temperature(u + potential_offset))}
        require(np.isfinite(temperature).all() and np.isfinite(residual).all(), "Thermal solve returned nonfinite values.")
        flows = boundary_outflow(mesh, groups, theta, kt)
        balance = heat_balance(mesh, residual, fixed, free, natural_free, prescriptions)
        scenario = {
            f"corner_temperatures_{temperature_unit}": assignments,
            f"temperature_range_{temperature_unit}": [float(temperature.min()), float(temperature.max())],
            "probes": probe_values,
            "heat_balance": balance,
            "fourier_outward_edge_flow_W": flows,
            "fourier_outward_net_W": math.fsum(flows.values()),
        }
        if curve is not None:
            scenario["kirchhoff"] = {f"base_temperature_{temperature_unit}": float(offset),
                                     "potential_range_above_base_W_per_m": potential_range.tolist(),
                                     f"continuous_temperature_range_{temperature_unit}": continuous_range.tolist()}
            if nonlinear_exchange:
                scenario["kirchhoff"]["ambient_exchange_solver"]=convergence
        if radiation is not None:
            scenario["radiation"] = {"power_sign": "positive outward from the shell",
                                     "gauss_points_per_segment": RADIATION_GAUSS_POINTS, **convergence,
                                     "boundaries": radiation_balance(radiation, radiant_powers, edge_K, flows, balance)}
        convection_powers = np.array([])
        if convection is not None:
            if nonlinear_exchange:
                convection_powers,edge_temperature,_,_=exchange["convection"]
            else:
                edge_theta = convection.basis @ theta
                edge_temperature=edge_theta+offset
                convection_powers = convection.coefficients * (edge_theta - (convection.ambient - offset))
            scenario["convection"] = {
                "power_sign": "positive outward from the shell",
                "gauss_points_per_segment": CONVECTION_GAUSS_POINTS,
                "boundaries": convection_balance(convection, convection_powers, edge_temperature, flows, temperature_unit, cover),
            }
            fixed_film = fixed_convection_rows(mesh, convection, convection_powers, fixed, prescriptions, residual,
                                               scenario["convection"]["boundaries"])
            balance.update(convection_on_prescribed_nodes_W=fixed_film,
                           prescribed_reaction_excluding_convection_W=balance["prescribed_net_W"] - fixed_film)
        if vertices:
            scenario[f"vertex_source_temperature_{temperature_unit}"] = {
                tag: float(temperature[row]) for tag, row in vertex_rows.items()}
        if vertices or source_report or edge_flux or convection is not None:
            combined_balance(balance, [row["power_W"] for row in source_report.values()], convection_powers, radiant_powers,
                             [row["power_W"] for row in vertices.values()], [row["inward_W"] for row in edge_flux.values()])
        if "rectangular_point_reference" in request:
            require(len(vertices) == 1 and not (source_report or edge_flux or prescriptions or radiating),
                    "Rectangle reference requires one point source, side insulation and top convection only.")
            scenario["rectangular_point_reference"] = check_rectangular_field(
                mesh, kt, thickness, groups, convecting, next(iter(vertices.values())), temperature, temperature_unit,
                request["rectangular_point_reference"], tolerance)
        output[name] = scenario
        fields[name] = (temperature, residual)

    result = {
        "method": "independent steady planar shell conduction",
        "material": material,
        "mesh": {"element": f"Tri{mesh.nodes.shape[1]}", "nodes": len(mesh.ids), "elements": len(mesh.nodes),
                 "area_m2": float(abs(mesh.det).sum() / 2), "max_plane_error_m": mesh.plane_error_m,
                 "max_midside_error_m": mesh.midside_error_m, "geometry_tolerance_m": tolerance},
        "boundary": cover, "unlisted_natural_edge_count": len(groups.get(UNLISTED, [])),
        "free_natural_node_count": len(natural_free), "conflicting_corners": conflicts, "scenarios": output,
    }
    if temperature_unit != "C" or radiation is not None:
        result["temperature_unit"] = temperature_unit
    if curve is not None:
        result["method"] = "independent steady planar shell conduction in Kirchhoff potential"
    if source_report:
        result["heat_sources"] = source_report
    if edge_flux:
        result["edge_heat_flux"] = edge_flux
    if vertices:
        result["vertex_heat_sources"] = vertices
    if conflicts:
        result["corner_heat_flow"] = {
            "affected_boundary_ids": sorted({name for conflict in conflicts.values()
                                             for name in conflict[f"prescribed_{temperature_unit}"]}),
            "flow_basis": "finite_mesh_and_assigned_corner_temperatures",
        }
    return result, mesh.ids, mesh.xyz, fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("nodes", type=Path)
    parser.add_argument("elements", type=Path)
    parser.add_argument("request", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fields", type=Path, help="Write temperature and nodal reaction for each scenario to a single CSV.")
    parser.add_argument("--source-weights", type=Path, help="Write each source element's integrated shape weights and loads.")
    args = parser.parse_args()

    targets = [path for path in (args.output, args.fields, args.source_weights) if path is not None]
    require(len({p.resolve() for p in targets}) == len(targets) and all(not p.exists() for p in targets),
            "Use a fresh path for each output.")
    source = {key: getattr(args, key).read_bytes() for key in ("nodes", "elements", "request")}
    weights = [] if args.source_weights is not None else None
    result, ids, xyz, fields = solve(source["nodes"], source["elements"], json.loads(source["request"]), source_weights=weights)
    result["input_sha256"] = {key: hashlib.sha256(data).hexdigest() for key, data in source.items()}
    if args.source_weights is not None:
        with args.source_weights.open("x", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(["source_id", "element_id", "shape_index", "node_id", "integral_N_dV_m3", "consistent_heat_W"])
            writer.writerows(weights)
    if args.fields is not None:
        with args.fields.open("x", newline="", encoding="utf-8") as f:
            writer = csv.writer(f, lineterminator="\n")
            temperature_unit = result.get("temperature_unit", "C")
            writer.writerow(["id", "x_m", "y_m", "z_m", *(f"{name}_{quantity}" for name in fields
                             for quantity in (f"temperature_{temperature_unit}", "net_heat_into_shell_W"))])
            for i, (node_id, location) in enumerate(zip(ids, xyz)):
                writer.writerow([node_id, *location, *(column[i] for cols in fields.values() for column in cols)])
    with args.output.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(result, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
    print(args.output)


if __name__ == "__main__":
    main()
