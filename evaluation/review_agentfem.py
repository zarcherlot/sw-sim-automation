"""Review a sealed CADFEM-Bench AgentFEM bracket using the publisher's raw fields."""
import argparse
from itertools import combinations
import json
import math
from pathlib import Path
import re
import sys
from zipfile import BadZipFile

import meshio
import numpy as np

if __package__:
    from .grade import EvidenceError, close, digest, local, number, read_json, require, verify_file
else:
    from grade import EvidenceError, close, digest, local, number, read_json, require, verify_file


FAMILY = "agentfem-bracket"
SOURCE = "evidence/data/web-agentfem-brackets"
SEAT = "seat_mean_displacement_mm"
PEAK = "max_displacement_mm"
AREA = "area_weighted_mean_down_mm"
NODAL = "node_arithmetic_mean_down_mm"
KEYS = (SEAT, PEAK)
REVIEW_STAGES = {"review_dispatching", "reviewing", "review_complete", "scored", "consolidated"}


def case_path(root, value):
    path = Path(value).resolve(strict=True)
    require(path.is_relative_to(root), f"Evidence escaped the case directory: {path}")
    return path


def indexed_row(path, task_id):
    selector = re.compile(r'"task_id"\s*:\s*' + re.escape(json.dumps(task_id)) + r'\s*[,}]')
    with path.open(encoding="utf-8-sig") as stream:
        rows = [json.loads(line) for line in stream if selector.search(line)]
    require(len(rows) == 1 and rows[0]["task_id"] == task_id, f"Expected one index row for {task_id} in {path.name}")
    return rows[0]


def native_input(directory, case):
    """Bind the approved input, candidate seal and independently reopened result."""
    inputs = case_path(directory, case["input_directory"])
    manifest = read_json(inputs / "input-manifest.json", case["input_manifest_sha256"])
    require(manifest["task_id"] == case["task_id"], "Input manifest names a different case")
    approved = {entry["path"]: entry for entry in manifest["files"]}
    require(len(approved) == len(manifest["files"]) and {"task.json", "case-plan.json", "part.step"} <= approved.keys(),
            "Incomplete or duplicate entries in approved input inventory")
    for name, entry in approved.items():
        verify_file(local(inputs, name), entry)
    task, plan = (read_json(local(inputs, name), approved[name]["sha256"]) for name in ("task.json", "case-plan.json"))
    require(task["task_id"] == plan["task_id"] == case["task_id"] and task["family"] == FAMILY
            and plan == case["frozen_checks"], "The case plan and task must match the coordinator's frozen inputs")

    proof_path = case_path(directory, case["verification"])
    proof = read_json(proof_path, case["verification_sha256"])
    require(proof["task_id"] == case["task_id"] and proof["case_thread_id"] == case["thread_id"]
            and proof["inputs_verified"] is True and proof["native_reopen_verified"] is True,
            "Independent verification must bind the input and native reopen")
    seal_path = case_path(directory, case["case_result"])
    require(seal_path.parent == case_path(directory, case["attempt_directory"])
            and case_path(directory, proof["case_result"]) == seal_path
            and proof["case_result_sha256"] == case["case_result_sha256"], "Independent verification names another seal")
    seal = read_json(seal_path, case["case_result_sha256"])
    require(seal["task_id"] == case["task_id"] and seal["status"] == "sealed"
            and seal["input_manifest_sha256"] == case["input_manifest_sha256"], "Seal does not bind the approved input")
    return task, plan, approved["part.step"]["sha256"], proof_path, proof, seal_path, seal


def pinned(run, record):
    path = local(run, record["path"])
    require(digest(path) == record["sha256"], f"Sealed digest mismatch: {path}")
    return path


def read_release(root):
    lines = (root / "SHA256SUMS.txt").read_text(encoding="utf-8-sig").splitlines()
    return {name: sha for sha, divider, name in (line.partition("  ") for line in lines) if divider}


def release_file(root, hashes, name):
    path = local(root, name)
    sha = hashes[name]
    require(digest(path) == sha, f"Release checksum mismatch: {name}")
    return path, {"path": path.as_posix(), "sha256": sha}


def point_binding(points, mesh_points):
    """Bind reordered exports bijectively within 1e-11 m in each coordinate."""
    require(points.shape == mesh_points.shape and len(points) > 0, "Fields do not cover the Gmsh point set")
    order = np.argsort(mesh_points[:, 0])
    x = mesh_points[order, 0]
    tolerance = 1e-11
    starts = np.searchsorted(x, points[:, 0] - tolerance)
    ends = np.searchsorted(x, points[:, 0] + tolerance, side="right")
    mapping = np.empty(len(points), dtype=np.int64)
    for index, (start, end) in enumerate(zip(starts, ends, strict=True)):
        possible = order[start:end]
        match = possible[np.all(np.abs(mesh_points[possible] - points[index]) <= tolerance, axis=1)]
        require(len(match) == 1, "Could not uniquely bind an exported point to the Gmsh mesh")
        mapping[index] = match[0]
    require(len(np.unique(mapping)) == len(points), "Field-to-mesh coordinate matches are not bijective")
    return mapping


def canonical_cells(cells):
    return np.unique(np.sort(cells, axis=1), axis=0)


def tetra_entities(tetra, width):
    return np.concatenate([tetra[:, slots] for slots in combinations(range(4), width)])


def region_plane(plan, role):
    spec = plan.get(role+"_plane")
    if spec is None:
        sign = -1 if role=="support" else 1
        return np.array([0.,0.,sign]), sign*number(plan[role+"_z_mm"],role+" plane")
    normal = np.asarray(spec["outward_normal"],dtype=float)
    point = np.asarray(spec["point_mm"],dtype=float)
    require(normal.shape==point.shape==(3,) and np.isfinite(normal).all() and np.isfinite(point).all()
            and abs(np.linalg.norm(normal)-1)<1e-8, "Expected an approved plane point and outward unit normal")
    return normal,float(normal@point)


def plane_triangles(points, triangles, at_m, tolerance_m, normal=(0,0,1)):
    on_plane = np.abs(points @ normal - at_m) <= tolerance_m
    surface = triangles[np.all(on_plane[triangles], axis=1)]
    nodes = np.unique(surface)
    require(len(nodes) and np.array_equal(nodes, np.flatnonzero(on_plane)),
             f"Exterior triangles do not cover the approved plane at offset {at_m} m")
    return nodes, surface


def triangle_geometry(points, triangles):
    vertices = points[triangles]
    areas = np.linalg.norm(np.cross(vertices[:, 1] - vertices[:, 0], vertices[:, 2] - vertices[:, 0]), axis=1) / 2
    require(np.isfinite(areas).all() and np.all(areas > 0), "Degenerate exterior triangle")
    return areas, vertices.mean(axis=1)


def plane_geometry(areas, centroids):
    return {"area_mm2": float(areas.sum() * 1e6),
            "centroid_mm": (np.average(centroids, weights=areas, axis=0) * 1000).tolist()}


def foot_geometry(triangles, areas, centroids):
    """Measure edge-connected support patches in any coordinate frame."""
    parents = list(range(len(triangles)))
    owner = {}

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    for i, triangle in enumerate(triangles):
        for pair in combinations(sorted(triangle),2):
            previous = owner.setdefault(pair,i)
            parents[root(i)] = root(previous)
    groups = {}
    for i in range(len(triangles)):
        groups.setdefault(root(i),[]).append(i)
    patches = [plane_geometry(areas[group],centroids[group]) for group in groups.values()]
    return sorted(patches,key=lambda patch: patch["centroid_mm"])


def audit_source_fields(mesh, points, displacement, triangles, summary, plan):
    require(points.ndim == 2 and points.shape[1] == 3 and displacement.shape == points.shape
            and np.isfinite(points).all() and np.isfinite(displacement).all(), "Invalid raw displacement arrays")
    require(triangles.ndim == 2 and triangles.shape[1] == 3 and triangles.dtype.kind in "iu"
            and triangles.size and triangles.min() >= 0 and triangles.max() < len(points), "Invalid raw surface triangles")
    require(np.isfinite(mesh.points).all(), "Non-finite Gmsh node coordinates")
    volume_kinds = {kind for kind in mesh.cells_dict if kind.startswith(("tetra", "hexahedron", "wedge", "pyramid", "voxel"))}
    require(volume_kinds == {"tetra"}, "Expected linear Gmsh geometry tetrahedra")
    tetra = mesh.cells_dict["tetra"]
    require(len(tetra) and np.array_equal(np.unique(tetra), np.arange(len(points)))
            and np.all(np.diff(np.sort(tetra, axis=1), axis=1) > 0),
            "Gmsh solid elements do not cover all exported nodes or contain repeated vertices")
    mapping = point_binding(points, mesh.points)
    facets, counts = np.unique(np.sort(tetra_entities(tetra, 3), axis=1), axis=0, return_counts=True)
    require(counts.max() <= 2 and len(triangles) == int(np.count_nonzero(counts == 1))
            and np.array_equal(facets[counts == 1], canonical_cells(mapping[triangles])),
            "Exported triangles differ from the exterior of the Gmsh solid")
    edges = canonical_cells(tetra_entities(tetra, 2))
    p2_nodes = len(points) + len(edges)
    require(summary["dofs"] == 3 * p2_nodes, "Published DOF count does not match a three-component Tet P2 field")

    tolerance_m = plan["mesh_plane_tolerance_mm"] / 1000
    support_normal, support_at = region_plane(plan,"support")
    seat_normal, seat_at = region_plane(plan,"seat")
    foot_nodes, foot = plane_triangles(points, triangles, support_at / 1000, tolerance_m,support_normal)
    foot_areas, foot_centers = triangle_geometry(points, foot)
    seat_nodes, seat = plane_triangles(points, triangles, seat_at / 1000, tolerance_m,seat_normal)
    seat_areas, seat_centers = triangle_geometry(points, seat)
    magnitudes_mm = np.linalg.norm(displacement, axis=1) * 1000
    peak = int(np.argmax(magnitudes_mm))
    down_mm = -1000 * (displacement @ seat_normal)
    lengths_mm = np.linalg.norm(mesh.points[edges[:, 0]] - mesh.points[edges[:, 1]], axis=1) * 1000
    return {
        "bbox_mm": (1000 * np.r_[points.min(axis=0), points.max(axis=0)]).tolist(),
        "linear_geometry_nodes": len(points), "volume_tetra4": len(tetra), "unique_edges": len(edges),
        "p2_displacement_nodes_inferred": p2_nodes, "p2_scalar_dofs_published": summary["dofs"],
        "mesh_corner_edge_length_mm": {"minimum": float(lengths_mm.min()), "median": float(np.median(lengths_mm)),
                                      "maximum": float(lengths_mm.max())},
        "max_field_to_gmsh_coordinate_difference_m": float(np.abs(points - mesh.points[mapping]).max()),
        "exported_exterior_triangles": len(triangles), "exported_interior_nodes": len(points) - len(np.unique(triangles)),
        "support_faces": foot_geometry(foot, foot_areas, foot_centers),
        "fixed_sample_nodes": len(foot_nodes), "fixed_sample_max_displacement_mm": float(magnitudes_mm[foot_nodes].max()),
        "seat": {**plane_geometry(seat_areas, seat_centers), "nodes": len(seat_nodes), "triangles": len(seat),
                 "arithmetic_mean_mm": float(down_mm[seat_nodes].mean()),
                 "linear_interpolant_area_mean_mm": float(np.average(down_mm[seat].mean(axis=1), weights=seat_areas))},
        "peak": {"magnitude_mm": float(magnitudes_mm[peak]), "field_row_zero_based": peak,
                 "xyz_mm": (1000 * points[peak]).tolist(), "vector_mm": (1000 * displacement[peak]).tolist(),
                 "on_exterior": bool(np.any(triangles == peak))},
    }


def check_published_conditions(record, summary, source, plan, proof, inspection):
    require(record["geometry"]["valid"] is True and record["geometry"]["solids"] == 1
            and "factor 1000" in record["units"]["cad"], "Catalog does not establish the single-solid CAD scale correction")
    body, = inspection["bodies"]
    require(len(body["faces"]) == record["geometry"]["faces"] and np.allclose(source["bbox_mm"],
            1000 * np.asarray(body["extents_m"]), rtol=0, atol=plan["cad_plane_tolerance_mm"]),
            "Normalized native body and original field bounds or face inventory differ")
    material = record["material"]
    for published_key, key in (("young_modulus_Pa", "young_pa"), ("poisson_ratio", "poisson"), ("density_kg_m3", "density_kg_m3")):
        close(material[published_key], plan["material"][key], f"published material {key}")
    boundaries = record["boundary_conditions"]
    for plane, role in (("fixed_plane_m", "support"), ("traction_plane_m", "seat")):
        normal, offset = region_plane(plan,role)
        published = boundaries[plane]
        if isinstance(published,dict):
            actual = np.asarray(published["normal"],dtype=float)
            point = np.asarray(published["point_m"],dtype=float)
        else:
            axis, separator, coordinate = published.partition("=")
            require(separator and axis in ("x","y","z"), f"Unsupported published plane definition for {plane}")
            actual = np.eye(3)["xyz".index(axis)]
            point = actual*float(coordinate)
        require(actual.shape==point.shape==(3,) and abs(abs(normal@actual)-1)<1e-8, f"Published {plane} normal differs")
        close(1000*float(normal@point),offset,plane,absolute=plan["cad_plane_tolerance_mm"])
    require(source["fixed_sample_max_displacement_mm"] <= plan["fixed_displacement_abs_limit_mm"],
            "The source field shows nonzero displacement on a fixed plane")
    remaining = list(proof["support_faces"])
    require(len(remaining)==len(source["support_faces"]), "The number of physical support patches differs")
    for measured in source["support_faces"]:
        matches = [i for i,native in enumerate(remaining) if np.allclose(measured["centroid_mm"],
                   native["centroid_mm"],rtol=0,atol=plan["cad_plane_tolerance_mm"])]
        require(len(matches)==1,"A source support patch does not uniquely match the native selection")
        native = remaining.pop(matches[0])
        require(abs(measured["area_mm2"] / native["area_mm2"] - 1) <= plan["mesh_area_relative_limit"],
                "A faceted source foot area differs from the native selection beyond the mesh-area tolerance")
    native_seat = proof["seat_geometry"]
    close(source["seat"]["area_mm2"], native_seat["area_mm2"], "Source seat area")
    require(np.allclose(source["seat"]["centroid_mm"], native_seat["centroid_mm"], rtol=0,
                        atol=plan["cad_plane_tolerance_mm"]), "Source seat centroid differs from the native selection")
    normal, _ = region_plane(plan,"seat")
    pressure = float(-(normal @ boundaries["traction_Pa"]))
    require(np.allclose(boundaries["traction_Pa"],-pressure*normal,rtol=0,atol=1e-7),"Source load is not normal to the approved seat")
    close(pressure / 1e6, proof["effective_pressure_MPa"], "Source uniform pressure")
    for total in (summary["load_N"], record["physical_load_N"], pressure * source["seat"]["area_mm2"] / 1e6):
        close(total, plan["force_N"], "Source total load")


def audit_publication(release, hashes, ref, plan, source_id, geometry_sha, proof, inspection):
    expected = {"notes": f"{SOURCE}/README.md", "catalog": f"{SOURCE}/catalog.json",
                **{key: f"{SOURCE}/cases/{source_id}/{name}" for key, name in
                   (("summary", "summary.json"), ("fields", "fields.npz"), ("mesh", "geometry.msh"), ("original_step", "geometry.step"))}}
    require(set(expected.values()) <= set(ref["evidence_files"]), "Reference row does not identify its original field package")
    evidence = {key: release_file(release, hashes, f"evaluator/{name}") for key, name in expected.items()}
    source_catalog = read_json(evidence["catalog"][0])
    record, = (row for row in source_catalog["records"] if row["id"] == source_id and row["split"] == "test")
    for catalog_key, evidence_key in (("source_summary", "summary"), ("fem_fields", "fields"),
                                      ("mesh", "mesh"), ("cad", "original_step")):
        require(f"{SOURCE}/{record[catalog_key]}" == expected[evidence_key], "Catalog points at another design artifact")
    require(record["units"]["field_coordinates"] == record["units"]["displacement"] == "m",
            "Published field units are not metres")
    notes = evidence["notes"][0].read_text(encoding="utf-8-sig")
    nominal = re.search(r"The nominal mesh size is ([\d.]+) mm", notes)
    require(nominal and all(text in notes for text in ("Top-seat deflection is a nodal mean",
            "exported displacement is sampled at linear mesh nodes", "3D quadratic displacement elements", "fixed foot undersides")),
            "Publisher notes do not establish the sampling, support and mesh protocol")
    _, curated = release_file(release, hashes, f"candidate/tasks/{ref['task_id']}/geometry.step")
    require(curated["sha256"] == geometry_sha
            and any("scaled x1000" in flag for flag in ref["flags"]), "Approved STEP is not the release's normalized case geometry")
    summary = read_json(evidence["summary"][0])
    require(summary["design"]["name"] == source_id and "3D linear elasticity" in summary["scope"],
            "Source summary does not establish this design's static analysis")
    with np.load(evidence["fields"][0], allow_pickle=False) as field:
        points, displacement, triangles = (field[key] for key in ("points", "displacement", "triangles"))
    try:
        mesh = meshio.read(evidence["mesh"][0])
    except SystemExit as error:
        raise EvidenceError("Could not read the original Gmsh mesh") from error
    source = audit_source_fields(mesh, points, displacement, triangles, summary, plan)
    close(source["linear_geometry_nodes"], record["field_nodes"], "catalog field node count")
    close(source["exported_exterior_triangles"], record["surface_triangles"], "catalog exterior triangle count")
    close(len(np.unique(triangles)), record["surface_nodes"], "catalog exterior node count")
    source.update(nominal_mesh_mm=float(nominal[1]), material=record["material"], boundary_conditions=record["boundary_conditions"],
                  total_load_N=summary["load_N"], scope=summary["scope"], publisher_revision=source_catalog["revision"],
                  geometry_protocol="Gmsh Tet4 geometry, three-component P2 displacement; vertex-only exported field",
                  case_geometry=record["geometry"], published_summary_displacement_mm={key: summary[key] for key in KEYS},
                  catalog_displacement_mm={key: record["reference"][key] for key in KEYS})
    pairing_issues = []
    try:
        check_published_conditions(record, summary, source, plan, proof, inspection)
    except (ValueError, KeyError, TypeError) as error:
        pairing_issues.append(f"Published setup pairing: {error}")
    files = {name: item[1] for name, item in evidence.items()} | {"normalized_step": curated}
    return source, files, pairing_issues


def native_corners(folder, level, plan, source_peak_mm=None):
    """Use sealed CSVs for a vertex-only sampling diagnostic."""
    tables = {Path(record["path"]).name: pinned(folder, record) for record in level["displacement_mesh"]}
    require(tables.keys() == {"nodes.csv", "displacements.csv", "tet10.csv", "displacement-mesh.json"},
            "Native displacement mesh members are incomplete")
    xyz = np.loadtxt(tables["nodes.csv"], delimiter=",", skiprows=1, ndmin=2)
    u = np.loadtxt(tables["displacements.csv"], delimiter=",", skiprows=1, ndmin=2)
    tetra = np.loadtxt(tables["tet10.csv"], delimiter=",", skiprows=1, ndmin=2, dtype=np.int64)
    xyz, u = (table[np.argsort(table[:, 0])] for table in (xyz, u))
    ids = xyz[:, 0]
    require(xyz.shape == u.shape == (level["nodes"], 4) and tetra.shape == (level["elements"], 11)
            and len(ids) == len(np.unique(ids)) and np.array_equal(ids, u[:, 0])
            and np.isfinite(xyz).all() and np.isfinite(u).all(), "Native CSV mesh and displacement data do not agree")
    corners = np.unique(tetra[:, 1:5])
    mask = np.isin(ids, corners)
    normal, offset = region_plane(plan,"seat")
    on_seat = np.abs(xyz[:, 1:] @ normal - offset) <= plan["mesh_plane_tolerance_mm"]
    require(int(mask.sum()) == len(corners) and np.any(mask & on_seat), "Native vertex-only sample is incomplete")
    magnitudes = np.linalg.norm(u[:, 1:], axis=1)
    peak = int(np.argmax(np.where(mask, magnitudes, -1)))
    record = {"vertices": len(corners), "seat_vertices": int(np.count_nonzero(mask & on_seat)),
              "seat_arithmetic_mean_mm": float((-u[mask & on_seat,1:] @ normal).mean()),
              PEAK: float(magnitudes[peak]), "peak_xyz_mm": xyz[peak, 1:].tolist()}
    if source_peak_mm is not None:
        distances = np.linalg.norm(xyz[:, 1:] - source_peak_mm, axis=1)
        nearest = int(np.argmin(distances))
        record["nearest_native_node_to_source_peak"] = {
            "distance_mm": float(distances[nearest]), "xyz_mm": xyz[nearest, 1:].tolist(),
            "magnitude_mm": float(magnitudes[nearest]),
        }
    return record


def native_levels(folder, seal, proof, plan, source, issues):
    rows = []
    sealed, verified = seal["levels"], proof["levels"]
    require(len(sealed) == len(verified) and len(verified) >= max(2, plan["minimum_levels"]),
            "Independent level inventory differs from the seal")
    require([row["size_mm"] for row in verified] == plan["mesh_sizes_mm"][:len(verified)],
            "Independent level inventory differs from the frozen mesh sequence")
    if proof.get("physical_checks_passed") is not True or seal.get("mesh_gate_passed") is not True:
        issues.append("Verified native physics and mesh convergence gates did not both pass.")
    for measured, level in zip(verified, sealed, strict=True):
        require(all(measured[key] == level[key] for key in (PEAK, "seat", "nodes", "elements"))
                and measured["size_mm"] == level["mesh_size_mm"], "Independent measurements differ from the seal")
        size = measured["size_mm"]
        verification = measured["independent_native_verify"]
        if verification["ok"] is not True or verification["support_reopen_matched"] is not True:
            issues.append(f"Native result/support reopen was unproven on the {size} mm mesh.")
        listing = verification.get("solver_listing", {})
        if listing.get("flags", {}).get("IGRAV") != 0:
            issues.append(f"The native {size} mm solver listing lacks a zero-gravity confirmation.")
        row = {"mesh_size_mm": size, "nodes": measured["nodes"], "tetra10": measured["elements"],
               PEAK: measured[PEAK], "peak_xyz_mm": [1000*x for x in measured["peak_xyz_m"]],
               "seat": measured["seat"], "force_balance_relative": measured["force_balance_relative"],
               "solver_listing_flags": listing.get("flags", {})}
        try:
            row["vertex_only_diagnostic"] = native_corners(folder, level, plan, source["peak"]["xyz_mm"] if source else None)
        except (OSError, ValueError, KeyError, TypeError) as error:
            row["vertex_only_diagnostic_issue"] = str(error)
        rows.append(row)
    return rows


def check_native_conditions(definition, plan, proof):
    require(plan["physics"] == "linear_static" and plan["step"] == 1 and plan["mesh_order"] == 2,
            "Expected the frozen step-1 linear static Tet10 analysis")
    require(not any(definition[key] for key in ("large_displacement", "soft_springs", "inertial_relief",
            "thermal_results", "flow_pressure", "contact_sets", "component_contacts")), "Native analysis options differ")
    material, = definition["materials"]
    require(material["model_type"] == "swsMaterialModelTypeLinearElasticIsotropic", "Native material is not linear isotropic")
    for prop, key in (("EX", "young_pa"), ("NUXY", "poisson"), ("DENS", "density_kg_m3")):
        item = material["properties_SI"][prop]
        require(item["temperature_curve"] is False, f"Native material {key} varies with temperature")
        close(item["value"], plan["material"][key], f"native {key}")
    fixed, load = definition["boundaries"]
    require(fixed["parameters"]["restraint_type"] == "swsRestraintTypeFixed"
            and len(fixed["selected"]) == len(proof["support_faces"]) > 0, "Native fixed patches are unproven")
    loaded, = load["selected"]
    for face, role in [(face,"support") for face in fixed["selected"]] + [(loaded,"seat")]:
        normal, offset = region_plane(plan,role)
        require(face["surface"]=="plane" and np.allclose(face["normal"],normal,rtol=0,atol=1e-8),
                "Native boundary plane normal differs")
        point = face.get("plane_point_m")
        if point is None:
            axis = int(np.argmax(abs(normal)))
            require(abs(normal[axis])==1,"A slanted native face requires a saved plane point")
            point = np.asarray(face["box_m"][:3])
            close(float(1000*normal[axis]*face["box_m"][axis+3]),offset,"native boundary plane",
                  absolute=plan["cad_plane_tolerance_mm"])
        close(1000*float(normal@point),offset,"native boundary plane",absolute=plan["cad_plane_tolerance_mm"])
    parameters = load["parameters"]
    normal, _ = region_plane(plan,"seat")
    require(np.allclose(parameters["components"],-plan["force_N"]*normal,rtol=1e-10,atol=1e-9)
            and parameters["nonuniform"] is False
            and parameters["unit"] == "swsForceUnitNOrNm" and not any(parameters["moments_enabled"]),
            "Native load is not the uniform downward force")
    close(loaded["area_m2"] * 1e6, proof["seat_geometry"]["area_mm2"], "Native selected seat area")
    close(plan["force_N"] / proof["seat_geometry"]["area_mm2"], proof["effective_pressure_MPa"], "Native effective pressure")
    return {"study": definition["study"], "configuration": definition["configuration"],
            "physics": plan["physics"], "step": plan["step"], "mesh_order": plan["mesh_order"],
            "material": {key: material["properties_SI"][prop]["value"]
                         for prop, key in (("EX", "young_pa"), ("NUXY", "poisson"), ("DENS", "density_kg_m3"))},
            "support_faces": proof["support_faces"], "seat": proof["seat_geometry"],
            "applied_force_N": parameters["components"], "effective_pressure_MPa": proof["effective_pressure_MPa"]}


def metric(value, reference, definition, issues):
    require(reference["graded"] is True and reference["kind"] == "displacement"
            and reference["tol"]["kind"] == "rel" and definition["unit"] == "mm", "Unexpected published grading rule")
    target = number(reference["value"], "published reference")
    tolerance = number(reference["tol"]["value"], "relative tolerance")
    require(target > 0 and tolerance >= 0, "Invalid displacement reference or tolerance")
    signed = number(value, "verified native value") - target
    error = abs(signed) / target
    if issues:
        status = "indeterminate"
    else:
        status = "met" if error <= tolerance else "unmet"
    return {"unit": "mm", "value": value, "reference_value": target, "relative_tolerance": tolerance,
            "relative_error": error, "signed_difference_mm": signed, "signed_relative_error": signed / target,
            "within_published_relative_tolerance": error <= tolerance, "metric_definition": definition["definition"],
            "published_provenance": reference["provenance"], "pairing_issues": list(issues), "numerical_status": status}


def relative_difference(value, baseline):
    return (value - baseline) / baseline


def displacement_values(level):
    return {SEAT: level["seat"][NODAL], PEAK: level[PEAK], AREA: level["seat"][AREA]}


def comparison_diagnostics(levels, source, metrics):
    coarse, fine = map(displacement_values, levels[-2:])
    references = {key: metrics[key]["reference_value"] for key in KEYS}
    adjacent = {key: abs(relative_difference(coarse[key], value)) if value else None for key, value in fine.items()}
    for row in levels:
        row["signed_relative_differences_from_published"] = {
            key: relative_difference(value, references[SEAT if key == AREA else key])
            for key, value in displacement_values(row).items()
        }
        vertex = row.get("vertex_only_diagnostic")
        if vertex:
            vertex["signed_relative_differences_from_published"] = {
                SEAT: relative_difference(vertex["seat_arithmetic_mean_mm"], references[SEAT]),
                PEAK: relative_difference(vertex[PEAK], references[PEAK]),
            }
    diagnostics = {
        "last_adjacent_relative_changes": adjacent,
        "fine_native_area_minus_nodal_mm": fine[AREA] - fine[SEAT],
        "published_nodal_sampling": "Original P2 edge-node displacements are unavailable in the published NPZ.",
    }
    if source:
        linear_area, arithmetic = (source["seat"][key] for key in ("linear_interpolant_area_mean_mm", "arithmetic_mean_mm"))
        diagnostics.update(published_linear_area_minus_nodal_mm=linear_area-arithmetic,
                           fine_native_area_vs_published_linear_area_signed_relative=
                           relative_difference(fine[AREA], linear_area) if linear_area else None)
    return diagnostics


def supplemental_reproduction(release, hashes, ref):
    candidates = [name for name in ref["evidence_files"]
                  if name.startswith("evidence/reproduction-") and name.endswith("/comparison.json")]
    if not candidates:
        return None
    (name,) = candidates
    path, receipt = release_file(release, hashes, f"evaluator/{name}")
    (replay,) = (item for item in read_json(path)["records"] if item["task_id"] == ref["task_id"])
    return {"evidence": receipt, "role": "independent mesh trend; published tolerances and targets govern scoring",
            "levels": [{"mesh_size_mm": run["mesh_size_mm"], "solver": run["solver"],
                        "outputs": run["outputs"]} for run in replay["runs"]]}


def score(ledger_path, task_id, review_key, output):
    ledger_path = ledger_path.resolve(strict=True)
    ledger = read_json(ledger_path)
    case, = (row for row in ledger["cases"] if row["task_id"] == task_id)
    review = case["review"]
    require(case["stage"] in REVIEW_STAGES and review["key"] == review_key, "Review key differs from the coordinator dispatch")
    directory = local(ledger_path.parent, f"cases/{task_id}")
    review_dir = directory / f"review-{review['attempt']:02d}"
    require(output.is_absolute() and output.resolve().parent == review_dir,
            "Use an absolute output path in the dispatched case's review directory")
    task, plan, cad_sha, proof_path, proof, seal_path, seal = native_input(directory, case)
    folder = seal_path.parent
    definition = read_json(pinned(folder, seal["definition"]))
    inspection = read_json(pinned(folder, seal["inspection"]))
    release = Path(ledger["source_root"]).resolve(strict=True)
    hashes = read_release(release)
    index, index_evidence = release_file(release, hashes, "evaluator/references.jsonl")
    ref = indexed_row(index, task_id)
    require(ref["family"] == FAMILY and ref["status"] == "active" and ref["grader"] == "numeric",
            "Expected an active numeric AgentFEM reference")
    outputs = {row["key"]: row for row in task["outputs"]}
    require(outputs.keys() == ref["references"].keys() == set(KEYS)
            and outputs[SEAT] == plan["seat_metric"] and outputs[PEAK] == plan["metric"], "Unexpected published metric keys")

    issues = []
    native_setup = None
    try:
        native_setup = check_native_conditions(definition, plan, proof)
    except (ValueError, KeyError, TypeError) as error:
        issues.append(f"Native setup pairing: {error}")
    source = None
    release_evidence = {"reference_index": index_evidence}
    try:
        prefix = f"{SOURCE}/cases/"
        source_ids = [name[len(prefix):].split("/")[0] for name in ref["evidence_files"]
                      if name.startswith(prefix) and name[len(prefix):].endswith("/summary.json")
                      and name[len(prefix):].count("/")==1]
        require(len(source_ids)==1 and source_ids[0],"Reference lacks a unique published source design")
        source, evidence, source_issues = audit_publication(release, hashes, ref, plan, source_ids[0], cad_sha, proof, inspection)
        release_evidence.update(evidence)
        issues.extend(source_issues)
    except (OSError, ValueError, KeyError, TypeError, BadZipFile) as error:
        issues.append(f"Original source pairing: {error}")
    levels = native_levels(folder, seal, proof, plan, source, issues)
    by_key = {key: list(issues) for key in KEYS}
    if source:
        extracted = {SEAT: source["seat"]["arithmetic_mean_mm"], PEAK: source["peak"]["magnitude_mm"]}
        for key in KEYS:
            values = (source["published_summary_displacement_mm"][key], source["catalog_displacement_mm"][key], extracted[key])
            if not all(math.isclose(item, ref["references"][key]["value"], rel_tol=1e-10, abs_tol=1e-12) for item in values):
                by_key[key].append(f"The raw sampled field, publisher table, catalog and evaluator target disagree for {key}.")
    selected = displacement_values(levels[-1])
    metrics = {key: metric(selected[key], ref["references"][key], outputs[key], by_key[key]) for key in KEYS}
    metrics[SEAT]["pairing_convention"] = "Arithmetic mean of -UZ; publisher samples Tet4 vertices; native verified mean uses all seat nodes."
    metrics[PEAK]["pairing_convention"] = "Maximum XYZ magnitude over sampled solid nodes; publisher exports Tet4 vertices; native uses all Tet10 nodes."
    statuses = {item["numerical_status"] for item in metrics.values()}
    status = next(state for state in ("indeterminate", "unmet", "met") if state in statuses)
    diagnostics = comparison_diagnostics(levels, source, metrics)
    try:
        replay = supplemental_reproduction(release, hashes, ref)
        if replay:
            diagnostics["evaluator_reproduction"] = replay
    except (OSError, ValueError, KeyError, TypeError) as error:
        diagnostics["evaluator_reproduction_issue"] = str(error)
    return {"schema_version": 1, "task_id": task_id, "review_key": review_key, "numerical_status": status,
            "independent_verification": proof_path.as_posix(), "independent_verification_sha256": case["verification_sha256"],
            "case_result": seal_path.as_posix(), "case_result_sha256": case["case_result_sha256"],
            "metrics": metrics, "native_setup": native_setup, "native_levels": levels,
            "published_source": source, "release_evidence": release_evidence,
            "diagnostics": diagnostics}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("task_id")
    parser.add_argument("review_key")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        result = score(args.ledger, args.task_id, args.review_key, args.output)
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
        args.output.parent.mkdir(exist_ok=True)
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload + "\n")
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"AgentFEM review failed: {error}", file=sys.stderr)
        return 2
    fields = ("value", "reference_value", "relative_error", "relative_tolerance", "numerical_status")
    metrics = {key: {field: row[field] for field in fields} for key, row in result["metrics"].items()}
    print(json.dumps({"task_id": args.task_id, "numerical_status": result["numerical_status"], "metrics": metrics}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
