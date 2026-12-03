"""Audit the persisted quality and geometric measures of a Gmsh Tet10 mesh."""

import argparse
import hashlib
import json
from pathlib import Path

import gmsh
import numpy as np

TET10 = 11
TRI6 = 9
QUALITY_NAMES = ("minSJ", "minSICN")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def record(path):
    with path.open("rb") as stream:
        return {"path": path.resolve().as_posix(), "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def quality_record(tags, values, floor=None):
    minimum = int(np.argmin(values))
    result = {
        "minimum": float(values[minimum]),
        "minimum_element_tag": int(tags[minimum]),
        "percentiles_1_5_50": np.percentile(values, (1, 5, 50)).tolist(),
        "nonpositive_count": int(np.count_nonzero(values <= 0)),
    }
    if floor is not None:
        below = np.flatnonzero(values < floor)
        result.update(floor=floor, below_floor_count=len(below),
                      first_below_floor_element_tags=sorted(map(int, tags[below]))[:20])
    return result


def measure_elements(kind, quadrature, entity=-1):
    mesh = gmsh.model.mesh
    tags, _ = mesh.getElementsByType(kind, entity)
    require(len(tags), f"No elements of type {kind} on entity {entity}")
    integration_points, weights = mesh.getIntegrationPoints(kind, quadrature)
    _, determinants, _ = mesh.getJacobians(kind, integration_points, entity)
    require(len(determinants) == len(tags) * len(weights) and np.all(np.isfinite(determinants)),
            "Invalid isoparametric Jacobian output")
    values = determinants.reshape(len(tags), len(weights))
    return {"element_count": len(tags), "quadrature_points_per_element": len(weights),
            "minimum_determinant": float(np.min(values)),
            "nonpositive_determinant_samples": int(np.count_nonzero(values <= 0)),
            "measure": float(np.sum(values @ weights))}


def midside_offsets(points, connectivity):
    reference = gmsh.model.mesh.getElementProperties(TET10)[4].reshape(10, 3)
    barycentric = np.column_stack((1 - reference.sum(axis=1), reference))
    edge_pairs = np.array([np.flatnonzero(node > 0) for node in barycentric[4:]])
    midpoints = (points[connectivity[:, edge_pairs[:, 0]]] + points[connectivity[:, edge_pairs[:, 1]]]) / 2
    distances = np.linalg.norm(points[connectivity[:, 4:]] - midpoints, axis=2)
    location = np.unravel_index(np.argmax(distances), distances.shape)
    return distances, int(location[0]), int(connectivity[:, 4:][location])


def measure_surface(name, physical):
    entities = list(map(int, gmsh.model.getEntitiesForPhysicalGroup(2, physical)))
    require(entities, f"Empty physical surface {name}")
    low, high = {}, {}
    for entity in entities:
        require(set(gmsh.model.mesh.getElementTypes(2, entity)) == {TRI6},
                f"Expected only Tri6 elements on physical surface {name} entity {entity}")
        low[entity] = measure_elements(TRI6, "Gauss6", entity)
        high[entity] = measure_elements(TRI6, "Gauss8", entity)
    area = sum(item["measure"] for item in high.values())
    require(area > 0, f"Physical surface {name} has nonpositive integrated area")
    return {
        "physical_tag": physical,
        "entity_tags": entities,
        "tri6_elements": sum(item["element_count"] for item in high.values()),
        "area_mm2": area,
        "area_Gauss6_mm2": sum(item["measure"] for item in low.values()),
        "minimum_surface_measure_jacobian_mm2": min(item["minimum_determinant"] for item in high.values()),
    }


def bind_cad(step, mesh_volume, surface_reports, pairs):
    gmsh.model.add("paired STEP")
    gmsh.option.setString("Geometry.OCCTargetUnit", "MM")
    gmsh.model.occ.importShapes(str(step.resolve()))
    gmsh.model.occ.synchronize()
    solids = gmsh.model.getEntities(3)
    require(len(solids) == 1, "CAD volume comparison requires one STEP solid")
    volume = gmsh.model.occ.getMass(*solids[0])
    require(np.isfinite(volume) and volume > 0, "Invalid CAD solid volume")
    faces = {tag for _, tag in gmsh.model.getBoundary(solids, oriented=False)}
    for name, tags in pairs.items():
        require(set(tags) <= faces, f"CAD tags for {name} are not faces of the paired solid")
        cad_area = sum(gmsh.model.occ.getMass(2, tag) for tag in tags)
        require(np.isfinite(cad_area) and cad_area > 0, f"Invalid CAD area for {name}")
        report = surface_reports[name]
        report.update(cad_face_tags=list(tags), cad_area_mm2=cad_area,
                      relative_area_error=abs(report["area_mm2"] - cad_area) / cad_area)
    return {"source": record(step), "cad_volume_mm3": volume,
            "relative_volume_error": abs(mesh_volume - volume) / volume,
            "surface_pairing": "Physical names and imported OpenCASCADE face tags supplied by the caller"}


def audit(mesh_path, step=None, surface_pairs=None, node_tags=(), min_sj=None):
    """Compare saved quadratic geometry with provenanced caller-selected CAD scopes."""
    pairs = {} if surface_pairs is None else surface_pairs
    require(not pairs or step is not None, "Surface pairing requires the matching STEP")
    require(min_sj is None or np.isfinite(min_sj) and 0 <= min_sj <= 1, "Minimum scaled Jacobian floor must be in [0,1]")
    gmsh.initialize()
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.open(str(mesh_path.resolve()))
        mesh = gmsh.model.mesh
        require(set(mesh.getElementTypes(3)) == {TET10}, "Expected a mesh with only type-11 volume elements")
        require(step is None or len(gmsh.model.getEntities(3)) == 1,
                "CAD volume comparison requires one meshed volume entity")
        element_tags, connectivity = mesh.getElementsByType(TET10)
        connectivity = connectivity.reshape(-1, 10)
        require(len(element_tags) == len(connectivity) > 0, "Incomplete Tet10 connectivity")
        ids, coordinates, _ = mesh.getNodes()
        order = np.argsort(ids)
        ids = ids[order]
        points = coordinates.reshape(-1, 3)[order]
        rows = np.searchsorted(ids, connectivity)
        require((rows < len(ids)).all() and np.array_equal(ids[rows], connectivity)
                and np.isfinite(points).all(), "Incomplete or invalid MSH node geometry")

        values = {name: mesh.getElementQualities(element_tags, name) for name in QUALITY_NAMES}
        require(all(v.shape == element_tags.shape and np.isfinite(v).all() for v in values.values()),
                "Gmsh returned incomplete or nonfinite quality")
        quality = {name: quality_record(element_tags, value, min_sj if name == "minSJ" else None)
                   for name, value in values.items()}
        volume = measure_elements(TET10, "Gauss4")
        distances, worst_element, worst_node = midside_offsets(points, rows)

        probes = {}
        for node in dict.fromkeys(node_tags):
            indices = np.flatnonzero(np.any(connectivity == node, axis=1))
            require(len(indices), f"Node tag {node} does not belong to a Tet10")
            j = np.searchsorted(ids, node)
            probes[str(node)] = {
                "xyz_mm": points[j].tolist(),
                "incident_elements": [
                    {"tag": int(element_tags[i]), **{name: float(v[i]) for name, v in values.items()}}
                    for i in indices[np.argsort(element_tags[indices])]
                ],
            }

        group_records = [(gmsh.model.getPhysicalName(2, tag), tag) for _, tag in gmsh.model.getPhysicalGroups(2)]
        surfaces = {}
        for name in pairs:
            matching = [tag for group_name, tag in group_records if group_name == name]
            require(len(matching) == 1, f"Expected one dimension-2 physical group named {name}")
            surfaces[name] = measure_surface(name, matching[0])
        cad = bind_cad(step, volume["measure"], surfaces, pairs) if step else None
        numerical_diagnostic_passed = (quality["minSJ"]["nonpositive_count"] == 0
                                       and quality["minSICN"]["nonpositive_count"] == 0
                                       and quality["minSJ"].get("below_floor_count", 0) == 0
                                       and volume["nonpositive_determinant_samples"] == 0
                                       and all(p["minimum_surface_measure_jacobian_mm2"] > 0 for p in surfaces.values()))
        volume["isoparametric_volume_mm3"] = volume.pop("measure")
        volume["minimum_determinant_mm3"] = volume.pop("minimum_determinant")
        return {
            "schema": "gmsh-tet10-quality/1", "gmsh_version": gmsh.__version__,
            "mesh": record(mesh_path), "coordinate_unit": "mm",
            "mesh_nodes": len(ids), "tet10_elements": len(element_tags),
            "quality_sampling": {"minSJ": "Gmsh sampled minimum scaled Jacobian",
                                 "minSICN": "Gmsh sampled minimum signed inverted condition number"},
            "quality": quality, "volume_Gauss4": volume, "step_comparison": cad, "physical_surfaces": surfaces,
            "midside_chord_offsets": {"sample": "per element-edge incidence",
                                      "percentile_95_mm": float(np.percentile(distances, 95)),
                                      "maximum_mm": float(distances.max()),
                                      "maximum_element_tag": int(element_tags[worst_element]),
                                      "maximum_midside_node_tag": int(ids[worst_node])},
            "probed_nodes": probes, "numerical_diagnostic_passed": numerical_diagnostic_passed,
        }
    finally:
        gmsh.finalize()


def parse_surface_pair(text):
    name, separator, raw_tags = text.partition("=")
    try:
        tags = tuple(map(int, raw_tags.split(",")))
    except ValueError:
        tags = ()
    if not (separator and name and tags and min(tags) > 0 and len(set(tags)) == len(tags)):
        raise argparse.ArgumentTypeError("Expected NAME=TAG[,TAG...] with distinct positive STEP face tags")
    return name, tags


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mesh_msh", type=Path, help="Gmsh MSH with coordinates in mm")
    parser.add_argument("--step-mm", type=Path, help="Source STEP describing the same single solid")
    parser.add_argument("--pair-surface", action="append", default=[], type=parse_surface_pair,
                        help="Physical name paired to independently verified OCC tags, e.g. load_bore=12,20")
    parser.add_argument("--node-tag", action="append", default=[], type=int, help="MSH node tag to probe")
    parser.add_argument("--min-sj", type=float, help="Optional project-specific scaled Jacobian floor")
    parser.add_argument("--output", type=Path, required=True, help="Fresh diagnostic JSON")
    args = parser.parse_args()
    pairs = dict(args.pair_surface)
    if len(pairs) != len(args.pair_surface) or pairs and args.step_mm is None:
        parser.error("Each physical name may be paired once and requires --step-mm")
    try:
        report = audit(args.mesh_msh, args.step_mm, pairs, args.node_tag, args.min_sj)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, allow_nan=False, indent=2)
        stream.write("\n")
    print(json.dumps({"tet10": report["tet10_elements"], "minSJ": report["quality"]["minSJ"]["minimum"],
                      "minSICN": report["quality"]["minSICN"]["minimum"], "output": str(args.output)}))
    return 0 if report["numerical_diagnostic_passed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
