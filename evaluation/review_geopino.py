"""Review a sealed GeoPINONet holed-plate compression/lateral blind run.

The CSV-only source profile supports a numerical tolerance comparison.
A same-setup verdict requires the ANSYS input that produced those fields.
"""

import argparse
import csv
import json
import math
from pathlib import Path
import re
from statistics import fmean
import sys

if __package__:
    from .grade import close, digest, local, number, read_json, require, verify_file
else:
    from grade import close, digest, local, number, read_json, require, verify_file


FAMILY = "geopinonet-holed-plate"
STUDIES = {"compression": "compression", "lateral": "lateral_bending"}
COLUMNS = ("x", "y", "z", "ux", "uy", "uz", "sxx", "syy", "szz", "sxy", "syz", "sxz")
CATALOG = "evidence/data/web-cad-fem-additions/catalog.json"
RELEASE_NOTES = "evidence/data/web-cad-fem-additions/README.md"
GEOMETRY_TOL_MM = 0.001
SHARED_MATERIAL = {"young_pa": 200e9, "poisson": 0.3}


def case_path(directory, value):
    path = Path(value).resolve(strict=True)
    require(path.is_relative_to(directory), f"Evidence escaped the case directory: {path}")
    return path


def indexed(records, key):
    result = {row[key]: row for row in records}
    require(len(result) == len(records), f"Duplicate {key} in evidence")
    return result


def approved_inputs(directory, case):
    inputs = case_path(directory, case["input_directory"])
    manifest = read_json(inputs / "input-manifest.json", case["input_manifest_sha256"])
    require(manifest["task_id"] == case["task_id"], "Input manifest belongs to another case")
    files = indexed(manifest["files"], "path")
    for name, item in files.items():
        verify_file(local(inputs, name), item)
    task = read_json(local(inputs, files["task.json"]["path"]))
    plan = read_json(local(inputs, files["case-plan.json"]["path"]))
    faces = read_json(local(inputs, files["faces.json"]["path"]))
    require(task["task_id"] == plan["task_id"] == case["task_id"] and task["family"] == FAMILY and
            plan == case["frozen_checks"] and plan["step"] == 1 and plan["physics"] == "linear_static",
            "The input is not the approved step-1 GeoPINONet plan")
    return task, plan, indexed(faces["faces"], "face_index"), files["part.step"]["sha256"]


def verified_handoff(directory, case):
    proof_path = case_path(directory, case["verification"])
    proof = read_json(proof_path, case["verification_sha256"])
    require(proof["task_id"] == case["task_id"] and proof["case_thread_id"] == case["thread_id"] and
            proof["inputs_verified"] is True and proof["native_reopen_verified"] is True,
            "Independent verification did not establish input and native reopening")
    seal_path = case_path(directory, case["case_result"])
    require(seal_path.parent == case_path(directory, case["attempt_directory"]) and
            case_path(directory, proof["case_result"]) == seal_path and
            proof["case_result_sha256"] == case["case_result_sha256"], "Independent verification names another seal")
    seal = read_json(seal_path, case["case_result_sha256"])
    require(seal["task_id"] == case["task_id"] and seal["status"] == "sealed" and
            seal["input_manifest_sha256"] == case["input_manifest_sha256"], "Case seal does not bind the approved input")
    return proof_path, proof, seal_path, seal


def reference_row(path, task_id):
    # Match the complete JSON string before parsing so unrelated reference rows are never decoded.
    selector = re.compile(r'"task_id"\s*:\s*' + re.escape(json.dumps(task_id)) + r'\s*[,}]')
    with path.open(encoding="utf-8-sig") as stream:
        (row,) = (json.loads(line) for line in stream if selector.search(line))
    require(row["task_id"] == task_id and row["family"] == FAMILY and
            row["status"] == "active" and row["grader"] == "numeric", "Expected a GeoPINONet numeric reference")
    return row


def verified_release_file(evaluator, hashes, name):
    path = local(evaluator, name)
    key = path.relative_to(evaluator.parent).as_posix()
    fingerprint = hashes[key]
    require(digest(path) == fingerprint, f"Release checksum mismatch: {name}")
    return path, {"path": path.as_posix(), "sha256": fingerprint}


def publication(evaluator, task, studies, cad_sha):
    hash_lines = (evaluator.parent / "SHA256SUMS.txt").read_text(encoding="utf-8-sig").splitlines()
    hashes = {path: fingerprint for fingerprint, separator, path in
              (line.partition("  ") for line in hash_lines) if separator}
    ref_path, ref_record = verified_release_file(evaluator, hashes, "references.jsonl")
    row = reference_row(ref_path, task["task_id"])
    require({CATALOG, RELEASE_NOTES}.issubset(row["evidence_files"]), "Reference omits its release sources")
    catalog_path, catalog_record = verified_release_file(evaluator, hashes, CATALOG)
    _, notes_record = verified_release_file(evaluator, hashes, RELEASE_NOTES)
    matches = [record for record in read_json(catalog_path)["records"]
               if record.get("cad_sha256") == cad_sha and record.get("source") == row["source"]["url"]]
    require(len(matches) == 1 and row["source"]["url"] == task["source"]["url"],
            "The publisher catalog does not pair the approved STEP to this release")
    catalog = matches[0]
    csv_files = {}
    fields_by_load = indexed(catalog["fem"], "load")
    for study, variant in studies.items():
        source_load = variant.get("source_load",STUDIES.get(study,study))
        fem = fields_by_load[source_load]
        name = f"evidence/geopinonet/{fem['archive_member']}"
        require(name in row["evidence_files"], f"{study} CSV is absent from the reference index")
        path, record = verified_release_file(evaluator, hashes, name)
        require(record["sha256"] == fem["sha256"], f"{study} CSV differs from the source catalog")
        condition = fem.get("condition_record")
        if condition is not None:
            require(condition["path"] in row["evidence_files"],"Published conditions are absent from the reference index")
            condition_path, condition_proof = verified_release_file(evaluator,hashes,condition["path"])
            require(condition_proof["sha256"]==condition["sha256"],"Published conditions differ from the source catalog")
            conditions=read_json(condition_path,condition["sha256"])
            require(conditions["cad_sha256"]==cad_sha and conditions["source_load"]==source_load,
                    "Published conditions refer to another geometry or load")
            fem = fem | {"verified_conditions":conditions}
            record["condition_record"]=condition_proof
        csv_files[study] = (path, record | {"archive_member": fem["archive_member"]}, fem)
    evidence = {
        "reference_index": ref_record, "catalog": catalog_record, "release_notes": notes_record,
        "publisher": row["source"], "archive": catalog["cad_archive"], "cad_archive_member": catalog["cad_archive_member"],
        "cad_sha256": cad_sha, "release_flags": row["flags"], "readiness": task["readiness"],
        "shared_material_config": SHARED_MATERIAL,
    }
    return row["references"], evidence, csv_files


def displacement_mm(row):
    return 1000 * math.hypot(*row[3:6])


def point_record(row):
    return {"xyz_mm": [1000 * value for value in row[:3]],
            "displacement_xyz_mm": [1000 * value for value in row[3:6]], "magnitude_mm": displacement_mm(row)}


def peak_comparison(rows, level, peak):
    position = level["peak_xyz_m"]
    nearest = min(rows, key=lambda row: math.dist(row[:3], position))
    distance_mm = 1000 * math.dist(nearest[:3], position)
    count = sum(1000 * math.dist(row[:3], position) <= GEOMETRY_TOL_MM for row in rows)
    same_point = count == 1
    return {
        "mesh_size_mm": level["size_mm"], "solidworks_peak_xyz_mm": [1000 * value for value in position],
        "solidworks_peak_mm": level["max_displacement_mm"], "source_nearest_point": point_record(nearest),
        "source_nearest_distance_mm": distance_mm, "source_points_within_coordinate_tolerance": count,
        "distance_to_source_global_peak_mm": 1000 * math.dist(position, peak[:3]),
        "solidworks_minus_source_at_same_point_mm": level["max_displacement_mm"] - displacement_mm(nearest)
        if same_point else None,
        "source_same_point_minus_source_global_peak_mm": displacement_mm(nearest) - displacement_mm(peak)
        if same_point else None,
    }


def plane_normal(face, default):
    normal = face.get("outward_normal",default)
    require(len(normal)==3 and abs(math.hypot(*normal)-1)<1e-8,"Expected an outward unit face normal")
    return normal


def offset_mm(point, origin, normal):
    return math.fsum((x-y)*n for x,y,n in zip(point,origin,normal,strict=True))


def nodal_traction(row, normal):
    xx,yy,zz,xy,yz,xz=row[6:12]
    return [math.fsum(x*n for x,n in zip(stress,normal,strict=True))
            for stress in ((xx,xy,xz),(xy,yy,yz),(xz,yz,zz))]


def audit_csv(path, fixed_face, loaded_face, levels):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        require(tuple(next(reader, ())) == COLUMNS, f"{path}: unexpected ANSYS column layout")
        rows = [tuple(float(value) for value in row) for row in reader]
    require(rows and all(len(row) == len(COLUMNS) and all(map(math.isfinite, row)) for row in rows),
            f"{path}: expected nonempty finite nodal data")
    peak = max(rows, key=displacement_mm)
    fixed_normal=plane_normal(fixed_face,[0,-1,0])
    loaded_normal=plane_normal(loaded_face,[0,1,0])
    fixed = [row for row in rows if abs(offset_mm([1000*x for x in row[:3]],fixed_face["centroid_mm"],fixed_normal)) <= GEOMETRY_TOL_MM]
    loaded = [row for row in rows if abs(offset_mm([1000*x for x in row[:3]],loaded_face["centroid_mm"],loaded_normal)) <= GEOMETRY_TOL_MM]
    area_m2 = loaded_face["area_mm2"] / 1e6
    tractions=[nodal_traction(row,loaded_normal) for row in loaded]
    return {
        "rows": len(rows), "unique_coordinates": len({row[:3] for row in rows}),
        "csv_coordinate_unit": "m", "csv_displacement_unit": "m", "csv_stress_unit": "Pa",
        "bbox_mm": [1000 * extrema(row[axis] for row in rows) for extrema in (min, max) for axis in range(3)],
        "peak": point_record(peak), "fixed_y_mm": fixed_face["centroid_mm"][1], "fixed_end_rows": len(fixed),
        "fixed_end_max_displacement_mm": max(map(displacement_mm, fixed), default=None),
        "loaded_y_mm": loaded_face["centroid_mm"][1], "loaded_end_rows": len(loaded),
        "loaded_end_mean_displacement_xyz_mm":
            [1000 * fmean(row[axis] for row in loaded) for axis in (3, 4, 5)] if loaded else None,
        "loaded_end_force_proxy_N":
            [area_m2 * fmean(component) for component in zip(*tractions)] if tractions else None,
        "force_proxy_basis": "Unweighted mean of recovered nodal stress times the approved face normal and area. "
                             "This estimates load direction and scale without the assembly mesh or source load record.",
        "peak_comparison_by_mesh": [peak_comparison(rows, level, peak) for level in levels],
    }


def sealed_json(directory, ref):
    return read_json(local(directory, ref["path"]), ref["sha256"])


def native_scope(attempt, receipt, study_proof, variant, case):
    sub_seal_path = local(attempt, receipt["result"]["path"])
    summary = read_json(sub_seal_path, receipt["result"]["sha256"])
    directory = sub_seal_path.parent
    require(directory == attempt / variant["id"] and summary["task_id"] == case["task_id"] and
            summary["input_manifest_sha256"] == case["input_manifest_sha256"] and summary["status"] == "sealed" and
            study_proof["metric"] == variant["metric"], "The native study does not bind the requested metric")
    levels = study_proof["levels"]
    require(levels and len(levels) == len(summary["levels"]), "The study seal and verification have different meshes")
    for sealed, observed in zip(summary["levels"], levels, strict=True):
        require(sealed["mesh_size_mm"] == observed["size_mm"] and
                sealed["max_displacement_mm"] == observed["max_displacement_mm"] and
                sealed["reaction_N"] == observed["reaction_N"] and
                sealed["manifest"]["sha256"] == observed["native_manifest_sha256"],
                "The independent mesh measurements differ from the study seal")
        close(sealed["force_balance_relative"], observed["force_balance_relative"], "recomputed force balance",
              absolute=1e-15, relative=1e-12)
    fine = summary["levels"][-1]
    fields = sealed_json(directory, fine["fields"])
    equilibrium = sealed_json(directory, fine["equilibrium"])
    definition = sealed_json(directory, summary["definition"])
    face_matches = sealed_json(directory, summary["face_matches"])
    native_material, = definition["materials"]
    materials = native_material["properties_SI"]
    (boundary,) = (item for item in definition["boundaries"] if item["parameters"]["kind"] == "restraint")
    (force_feature,) = (item for item in definition["boundaries"] if item["parameters"]["kind"] == "force")
    (fixed,) = face_matches["fixed_faces"]
    (loaded,) = face_matches["loaded_faces"]
    require(fields["static_step"] == equilibrium["static_step"] == 1 and
            fields["ures_max_mm"]["value"] == fine["max_displacement_mm"] and
            fields["ures_max_mm"]["xyz_m"] == levels[-1]["peak_xyz_m"],
            "Reopened field differs from the independent observation")
    return {
        "levels": [{key: level[key] for key in ("size_mm", "nodes", "elements", "max_displacement_mm", "peak_xyz_m",
                                               "reaction_N", "force_balance_relative", "max_fixed_displacement_mm")}
                   for level in levels],
        "fine_mesh_relative_change": study_proof["fine_mesh_relative_change"],
        "physical_checks_passed": study_proof.get("physical_checks_passed") is True and summary["mesh_gate_passed"] is True,
        "fixed_face_y_mm": fixed["centroid_mm"][1], "fixed_centroid_mm":fixed["centroid_mm"],
        "fixed_normal": boundary["selected"][0].get("normal"), "restraint_type": boundary["parameters"]["restraint_type"],
        "loaded_face_y_mm": loaded["face"]["centroid_mm"][1], "applied_force_N": equilibrium["applied_force_N"],
        "loaded_centroid_mm":loaded["face"]["centroid_mm"], "loaded_normal":force_feature["selected"][0].get("normal"),
        "uniform_face_force": force_feature["parameters"]["nonuniform"] is False,
        "loaded_face_area_mm2": loaded["face"]["area_mm2"], "static_step": fields["static_step"],
        "material": {"name": native_material["name"], "young_pa": materials["EX"]["value"],
                     "poisson": materials["NUXY"]["value"]},
    }


def compare_study(ref, source, fem, native, plan, fixed_face, loaded_face, expected_force, handoff_passed):
    require(ref["kind"] == "displacement" and ref["ref_class"] == "published_raw_field" and ref["graded"] is True and
            ref["tol"]["kind"] == "rel", "Expected a raw displacement reference with relative tolerance")
    target = number(ref["value"], "published displacement")
    tolerance = number(ref["tol"]["value"], "published relative tolerance")
    value = number(native["levels"][-1]["max_displacement_mm"], "SOLIDWORKS displacement")
    require(target > 0 and value > 0 and tolerance >= 0, "Invalid displacement reference or tolerance")
    difference = value - target
    relative_error = abs(difference) / target
    within = relative_error <= tolerance
    conditions = fem.get("verified_conditions")
    material=SHARED_MATERIAL
    issues=[]
    if conditions is None:
        issues.extend((
            "The published sources give the shared E and Poisson ratio. The original ANSYS material assignment for this case is unavailable.",
            "The ANSYS load record is unavailable. Nodal displacement and recovered stress support the applied end and direction, "
            "with a force estimate, while exact resultant, traction distribution and load integration remain unverified.",
            "The published nodal table lacks original discretization and replay metadata."))
    else:
        material={key:conditions["material"][key] for key in SHARED_MATERIAL}
        if (conditions["analysis_type"]!="linear_static" or conditions["step"]!=1 or
                conditions["fixed_face"]!=fixed_face or conditions["loaded_face"]!=loaded_face or
                conditions["force_N"]!=expected_force or conditions["load_distribution"]!="uniform" or
                conditions["mesh"]["node_count"]!=source["rows"] or not conditions["mesh"]["element_type"]):
            issues.append("The verified published conditions differ from the approved case or raw field.")
        if not ref["tol"].get("source"):
            issues.append("The reference does not establish a published tolerance for this metric.")
    if not handoff_passed or not native["physical_checks_passed"]:
        issues.append("One or more independently verified SOLIDWORKS physical or mesh checks lack a pass.")
    if any(native["material"][key] != plan["material"][key] or plan["material"][key] != expected
           for key, expected in material.items()):
        issues.append("SOLIDWORKS, the approved plan and the shared publisher material do not match.")
    sides = (("fixed",fixed_face,[0,-1,0]),("loaded",loaded_face,[0,1,0]))
    matches = []
    for name,face,default in sides:
        normal = plane_normal(face,default)
        centroid = native.get(name+"_centroid_mm")
        actual_normal = native.get(name+"_normal")
        if centroid is None:
            matches.append(normal==default and abs(native[name+"_face_y_mm"]-face["centroid_mm"][1])<=GEOMETRY_TOL_MM)
        else:
            matches.append(math.dist(centroid,face["centroid_mm"])<=GEOMETRY_TOL_MM and
                           actual_normal is not None and math.dist(actual_normal,normal)<1e-8)
    if (not all(matches) or
            native["restraint_type"] != "swsRestraintTypeFixed" or native["applied_force_N"] != expected_force or
            not native["uniform_face_force"]):
        issues.append("The SOLIDWORKS restraint or load readback differs from the approved planar setup.")
    expected_bbox = plan["source_complexity"]["cad_bbox_mm"]
    if source["rows"] != fem["rows"] or max(abs(a - b) for a, b in zip(source["bbox_mm"], expected_bbox, strict=True)) > GEOMETRY_TOL_MM:
        issues.append("The CSV coverage or converted nodal bounds differ from the release catalog or approved STEP.")
    if not math.isclose(source["peak"]["magnitude_mm"], target, rel_tol=1e-12, abs_tol=1e-15):
        issues.append("The raw nodal peak converted from metres differs from the published millimetre scalar.")
    fixed_max = source["fixed_end_max_displacement_mm"]
    end_u = source["loaded_end_mean_displacement_xyz_mm"]
    if fixed_max is None or fixed_max > plan["fixed_displacement_abs_limit_mm"]:
        issues.append("The source nodal field does not establish zero displacement on the approved fixed end.")
    if end_u is None or math.fsum(a * b for a, b in zip(end_u, expected_force, strict=True)) <= 0:
        issues.append("The source loaded-end displacement does not support the approved force direction.")
    return {
        "solidworks_mm": value, "reference_mm": target, "signed_difference_mm": difference,
        "relative_error": relative_error, "relative_tolerance": tolerance,
        "within_published_relative_tolerance": within, "difference_kind": "descriptive" if issues else "acceptance",
        "numerical_status": "indeterminate" if issues else ("met" if within else "unmet"), "pairing_issues": issues,
    }


def score(ledger_path, task_id, review_key, output):
    ledger_path = ledger_path.resolve(strict=True)
    ledger = read_json(ledger_path)
    (case,) = (row for row in ledger["cases"] if row["task_id"] == task_id)
    review = case["review"]
    require(case["stage"] in {"review_dispatching", "reviewing", "review_complete", "scored", "consolidated"} and
            review["key"] == review_key, "The review key does not match the coordinator dispatch")
    directory = local(ledger_path.parent, f"cases/{task_id}")
    review_dir = directory / f"review-{review['attempt']:02d}"
    require(output.is_absolute() and output.resolve().parent == review_dir,
            "Use an absolute output path in the dispatched case review directory")
    proof_path, proof, seal_path, seal = verified_handoff(directory, case)
    task, plan, faces, cad_sha = approved_inputs(directory, case)
    studies = indexed(plan["load_cases"], "id")
    receipts = indexed(seal["studies"], "id")
    verifications = indexed(proof["studies"], "id")
    require(studies and studies.keys() == receipts.keys() == verifications.keys(),
            "The independently verified study IDs differ from the approved plan")
    evaluator = (Path(ledger["source_root"]) / "evaluator").resolve(strict=True)
    references, evidence, csv_files = publication(evaluator, task, studies, cad_sha)
    task_outputs = indexed(task["outputs"], "key")
    require(task_outputs.keys() == references.keys() == {study["metric"]["key"] for study in studies.values()},
            "Publication has different metric keys from the approved studies")
    (fixed_index,) = plan["fixed_face_indices"]
    fixed_face = faces[fixed_index]
    metrics = {}
    for study_id, variant in studies.items():
        metric = variant["metric"]
        key = metric["key"]
        require(metric == task_outputs[key] and metric["unit"] == "mm", "Unexpected displacement metric for the study")
        (load,) = variant["loads"]
        loaded_face = faces[load["face_index"]]
        require(fixed_face["type"] == loaded_face["type"] == "plane" and fixed_index!=load["face_index"],
                "Expected distinct planar support and load regions")
        require(all("outward_normal" in face for face in (fixed_face,loaded_face)), "Expected approved face orientations")
        native = native_scope(seal_path.parent, receipts[study_id], verifications[study_id], variant, case)
        path, csv_evidence, fem = csv_files[study_id]
        source = audit_csv(path, fixed_face, loaded_face, native["levels"])
        ref = references[key]
        result = compare_study(ref, source, fem, native, plan, fixed_face, loaded_face, load["force_N"],
                               proof.get("physical_checks_passed") is True)
        metrics[key] = {"study_id": study_id, "metric_definition": metric["definition"], "unit": metric["unit"],
                        "published_provenance": ref["provenance"], "source_csv": csv_evidence,
                        "source_field": source, "solidworks_evidence": native, **result}
    statuses={item["numerical_status"] for item in metrics.values()}
    status=next(state for state in ("indeterminate","unmet","met") if state in statuses)
    return {
        "schema_version": 1, "task_id": task_id, "review_key": review_key, "numerical_status": status,
        "independent_verification": proof_path.as_posix(), "independent_verification_sha256": case["verification_sha256"],
        "native_physical_checks_passed": proof.get("physical_checks_passed") is True,
        "case_result": seal_path.as_posix(), "case_result_sha256": case["case_result_sha256"],
        "release_evidence": evidence, "metrics": metrics,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    parser.add_argument("task_id")
    parser.add_argument("review_key")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = score(args.ledger, args.task_id, args.review_key, args.output)
        payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        args.output.parent.mkdir(exist_ok=True)
        with args.output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
    except (OSError, TypeError, ValueError, KeyError, csv.Error) as error:
        print(f"GeoPINONet review failed: {error}", file=sys.stderr)
        return 2
    metrics = {key: {field: row[field] for field in ("solidworks_mm", "reference_mm", "signed_difference_mm",
                                                    "relative_error", "relative_tolerance", "numerical_status")}
               for key, row in result["metrics"].items()}
    print(json.dumps({"task_id": args.task_id, "numerical_status": result["numerical_status"], "metrics": metrics}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
