"""Match shell edge fixtures and disjoint planar material regions to a native mesh."""
from collections import defaultdict
from copy import deepcopy
import math

import numpy as np


def require(condition, message):
    if not condition:
        raise ValueError(message)


def boundary_edges(elements):
    adjacency = defaultdict(list)
    for _, nodes in elements:
        require(len(nodes) in (3, 6), "Expected triangular shell connectivity.")
        corners = nodes[:3]
        for i, j in ((0, 1), (1, 2), (2, 0)):
            ends = tuple(sorted((corners[i], corners[j])))
            middle = nodes[3+i:4+i]
            adjacency[ends].append((*ends, *middle))
    require(all(len(rows) <= 2 for rows in adjacency.values()), "Nonmanifold shell boundary.")
    return [rows[0] for rows in adjacency.values() if len(rows) == 1]


def edge_members(geometry, xyz, boundary):
    length = geometry["length_m"]
    tolerance = 2e-7 * max(1.0, length)
    circle = geometry.get("circle")
    a, b = geometry["ends_m"]
    if circle:
        center, normal = np.asarray(circle["center_m"], dtype=float), np.asarray(circle["normal"], dtype=float)
        normal /= np.linalg.norm(normal)
        radius = circle["radius_m"]
        sweep = length / radius
        if a is not None and b is not None:
            reference = (np.array(a) - center)/radius
            end = (np.array(b) - center)/radius
            angle = math.atan2(np.dot(np.cross(reference, end), normal), np.dot(reference, end))
            sign = 1 if abs((angle % math.tau) - sweep) < 1e-7 else -1
            require(abs(((sign*angle) % math.tau) - sweep) < 1e-7, "CAD arc sweep is ambiguous.")
        else:
            require(a is None and b is None and abs(sweep - math.tau) < 1e-7, "Circle lacks an unambiguous boundary.")

        def belongs(point):
            radial = point - center
            if abs(np.dot(radial, normal)) > tolerance or abs(np.linalg.norm(radial)-radius) > tolerance:
                return False
            if a is None:
                return True
            angle = math.atan2(np.dot(np.cross(reference, radial), normal), np.dot(reference, radial))
            progress = (sign*angle) % math.tau
            return progress <= sweep + tolerance/radius or progress >= math.tau - tolerance/radius
    else:
        require(a is not None and b is not None, "A straight shell edge is missing its endpoints.")
        point_a, point_b = np.array(a), np.array(b)
        direction = point_b - point_a
        require(abs(np.linalg.norm(direction)-length) < tolerance, "The saved support edge is not a straight segment.")

        def belongs(point):
            relative = point-point_a
            parameter = np.dot(relative,direction)/(length*length)
            return -tolerance/length <= parameter <= 1+tolerance/length and np.linalg.norm(relative-parameter*direction)<tolerance

    matched = [row for row in boundary if belongs(xyz[row[0]]) and belongs(xyz[row[1]])]
    measure = math.fsum(float(np.linalg.norm(xyz[row[1]]-xyz[row[0]])) for row in matched)
    require(matched and math.isclose(measure, length, rel_tol=.002),
            f"Edge support coverage {measure:.9g} m differs from CAD length {length:.9g} m.")
    nodes = sorted({node for row in matched for node in row})
    return nodes, {"cad_length_m":length, "mesh_boundary_length_m":measure, "curved":circle is not None}


def match_fixtures(model, xyz, elements):
    calibrated = deepcopy(model)
    boundary = boundary_edges(elements)
    evidence = []
    for fixture in calibrated["boundaries"]:
        if fixture["State"] != 0:
            continue
        for item in fixture["selected"]:
            geometry = item["geometry"]
            if geometry["kind"] != "edge":
                continue
            fitted, coverage = edge_members(geometry, xyz, boundary)
            supplied = set(item.get("nodes") or [])
            item["nodes"] = fitted
            evidence.append({"fixture":fixture["Name"],"api_nodes":len(supplied),"geometry_nodes":len(fitted),
                             "api_matches_geometry":supplied==set(fitted),"coverage":coverage})
    return calibrated, evidence


def assign_regions(model, xyz, elements, read_material):
    active = [row for row in model["materials"] if row["State"] == 0]
    require(active, "No active native shell material region.")
    regions = []
    coordinates = np.array([[xyz[n] for n in nodes[:3]] for _, nodes in elements])
    areas = np.linalg.norm(np.cross(coordinates[:,1]-coordinates[:,0], coordinates[:,2]-coordinates[:,0]),axis=1)/2
    assigned = np.zeros(len(elements), dtype=int)
    for index, material in enumerate(active, 1):
        face, = material["entities"]
        require(face["kind"]=="face" and face["surface"]=="plane", "Expected one native planar face per independent shell.")
        bounds = np.asarray(face["box_m"])
        mask = np.all((coordinates>=bounds[:3]-2e-7)&(coordinates<=bounds[3:]+2e-7),axis=(1,2))
        assigned[mask] += 1
        count = int(np.sum(mask))
        reconstructed_area = float(np.sum(areas[mask]))
        require(count and math.isclose(reconstructed_area, face["area_m2"], rel_tol=.002),
                f"Shell region {material['Name']} does not cover its CAD face area.")
        young, poisson, density, thickness = read_material({"materials":[material]},"shell")
        section={"name":f"REGION{index}","native_name":material["Name"],"elements":count,
                 "density_kg_m3":density,"young_Pa":young,"poisson":poisson,"thickness_m":thickness,
                 "native_area_m2":face["area_m2"],"mesh_corner_area_m2":reconstructed_area}
        rows=[row for row,member in zip(elements,mask) if member]
        regions.append((section,rows))
    require(np.all(assigned == 1), "Shell material faces must cover each element exactly once.")
    return regions
