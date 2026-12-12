"""Verify sealed static runs and grade them against an independent point reference."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

if __package__:
    from .reference_comparison import point_comparison
    from .decision import decide, matches_metric
else:
    from reference_comparison import point_comparison
    from decision import decide, matches_metric


SAVED_STUDY_SCHEMA = "saved-static-study/1"
SAVED_METRICS = {
    "ures_max_mm": ("displacement", "URES", "mm"),
    "von_nodal_max_MPa": ("stress", "VON", "MPa"),
}
SAVED_BOUNDARY_PARAMETERS = {
    "force": ("force_type", "unit", "normal_force_or_torque", "components_enabled", "components",
              "moments_enabled", "moments", "nonuniform"),
    "restraint": ("restraint_type", "unit_code", "coordinate_type", "translation_enabled", "translation",
                  "rotation_enabled", "rotation"),
    "elastic_support": ("unit", "stiffness_type", "normal_stiffness", "shear_stiffness"),
}


STATIC_REQUIRED_CHECKS = frozenset({
    "G0.metric_and_conditions_defined", "G1.study_readback_matches", "G2.mesh_and_solve_ok",
    "G2.results_from_current_run", "G2.reopened_value_matches", "G3.direction_and_location_plausible",
})


class EvidenceError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path, expected=None):
    raw = path.read_bytes()
    if expected is not None:
        require(hashlib.sha256(raw).hexdigest() == expected.lower(), f"{path}: SHA-256 mismatch")

    def json_float(token):
        value = float(token)
        require(math.isfinite(value), f"{path}: JSON number outside the finite range")
        return value

    def unique(pairs):
        fields = dict(pairs)
        require(len(fields) == len(pairs), f"{path}: repeated JSON key")
        return fields

    return json.loads(raw.decode("utf-8-sig"), parse_float=json_float, parse_constant=json_float,
                      object_pairs_hook=unique)


def number(value, field):
    require(type(value) in (int, float) and math.isfinite(value), f"{field}: expected a finite number")
    return value


def close(actual, expected, field, *, absolute=1e-12, relative=1e-9):
    require(math.isclose(number(actual, field), number(expected, field),
                         rel_tol=relative, abs_tol=absolute), f"{field}: {actual} differs from {expected}")


def exact(actual, expected, field):
    require(number(actual, field) == expected, f"{field}: submitted value differs from the native measurement")


def check_change(actual, change, field, scale=1):
    if change is None:
        require(actual is None, f"{field}: mesh change is undefined")
    else:
        close(actual, scale * change, field)


def vector(actual, expected, field):
    require(len(actual) == len(expected), f"{field}: vector length")
    for a, b in zip(actual, expected):
        close(a, b, field)


def local(root, relative):
    path = Path(relative)
    require(not path.is_absolute() and not path.drive and ".." not in path.parts, f"Invalid run path: {path}")
    file = (root / path).resolve()
    require(file.is_relative_to(root), f"Outside run directory: {file}")
    return file


def verify_file(path, ref):
    require(path.is_file() and path.stat().st_size == ref["bytes"] and digest(path) == ref["sha256"].lower(),
            f"{path}: missing file, byte count or digest mismatch")


def index_seal(seal, root, approved, *, kind="static_run_seal"):
    """Normalize the original manual envelope and the versioned relative-path envelope."""
    legacy = "schema_version" not in seal
    if legacy:
        require(Path(seal["run_directory"]).resolve() == root, "Legacy seal belongs to another run")
        inputs = {"brief" if k == "load_case_docx" else k: v for k, v in seal["inputs"].items()}
        declared = list(seal["artifacts"].values())
        for level in seal["mesh_levels"]:
            declared.extend(level["artifacts"].values())
        files = {}
        for ref in declared:
            path = Path(ref["path"]).resolve()
            require(path.is_relative_to(root) and path not in files, f"Foreign or duplicate artifact: {path}")
            files[path] = ref
        summary = Path(seal["artifacts"]["native_summary"]["path"]).resolve()
        inspection = Path(seal["artifacts"]["inspection"]["path"]).resolve()
    else:
        require(seal["kind"] == kind and seal["schema_version"] == 1, "Unsupported seal")
        inputs = seal["inputs"]
        files = {local(root, name): ref for name, ref in seal["files"].items()}
        require(len(files) == len(seal["files"]), "Duplicate artifact path")
        summary = local(root, seal["summary"])
        inspection = local(root, seal["inspection"]) if kind == "static_run_seal" else None
    require(set(inputs) == set(approved), "Declared and approved inputs differ")
    for role, expected in approved.items():
        ref = inputs[role]
        path = Path(expected["path"]).resolve()
        if legacy:
            require(Path(ref["path"]).resolve() == path, f"Unapproved input: {role}")
        require(ref["sha256"].lower() == expected["sha256"].lower(), f"Input digest differs: {role}")
        verify_file(path, ref)
    for path, ref in files.items():
        verify_file(path, ref)
    require(summary in files and (inspection is None or inspection in files), "Missing sealed summary or inspection")
    return legacy, files, summary, inspection


def metric_mode(signed, mode, extreme):
    if mode == "signed":
        return signed
    require((mode, extreme) in {("negative_magnitude", "min"), ("positive_magnitude", "max")},
            "Incompatible directional aggregation")
    return max(0, -signed if mode == "negative_magnitude" else signed)


def check_request(request, summary, inspection, exp):
    require(summary["unit"] == exp["unit"] == "mm", "Expected mm")
    require(exp["component"] in ("X", "Y", "Z", "projection") and exp["extreme"] in ("min", "max"),
            "Unknown requested metric")
    require(set(exp["material"]) == {"young_pa", "poisson", "density_kg_m3"}, "Incomplete frozen material")
    require(summary["engineering_requirement"] == "not_specified", "Unexpected engineering claim")
    require(len(exp["gravity_m_s2"]) == 3, "Expected a three-component gravity vector")
    for key in ("component", "extreme"):
        require(request[key] == summary[key] == exp[key], f"Wrong {key}")
    if exp["component"] == "projection":
        direction = exp["direction"]
        require(len(direction) == 3 and math.isclose(math.hypot(*direction),1.,abs_tol=1e-8),
                "The approved metric requires a unit projection direction")
        vector(request["direction"], direction, "requested projection direction")
        vector(summary["direction"], direction, "recorded projection direction")
    require(inspection["configuration"] == exp["configuration"] and
            (request.get("configuration") or exp["configuration"]) == exp["configuration"], "Wrong configuration")
    if request.get("configuration"):
        require(summary["configuration"] == exp["configuration"], "Summary configuration mismatch")
    else:
        require(inspection["configurations"] == [exp["configuration"]], "Ambiguous implicit configuration")
    regions = {}
    for key in ("fixed_face", "response_face"):
        approved = exp[key]
        if "face_ids" in approved:
            ids = approved["face_ids"]
            require(isinstance(ids,list) and ids and len(set(ids))==len(ids) and
                    request[key]=={"face_ids":ids} and request["model_sha256"].lower()==inspection["sha256"].lower(),
                    f"Wrong {key} CAD binding")
            inventory = inspection["bodies"][0]["faces"]
            choices = [[f for f in inventory if f.get("face_id")==face_id] for face_id in ids]
            require(all(len(faces)==1 for faces in choices), f"{key}: CAD IDs do not uniquely resolve in the inspection")
            regions[key] = [faces[0] for faces in choices]
        else:
            require(request[key] == {k: approved[k] for k in ("axis", "side")}, f"Wrong {key} selector")
    vector(request["gravity_m_s2"], exp["gravity_m_s2"], "gravity")
    for key, value in exp["material"].items():
        close(request["material"][key], value, f"requested material.{key}")
    for key, summary_key in (("mesh_rel_tol", "mesh_relative_tolerance"), ("balance_rel_tol", "balance_relative_tolerance")):
        require(0 < number(request[key], key) <= number(exp[key], key) and request[key] == summary[summary_key],
                f"Unapproved or inconsistent {key}")
    mesh_sizes = request["mesh_mm"]
    require(len(mesh_sizes) >= 2 and all(number(s, "mesh size") > 0 for s in mesh_sizes) and
            all(a > b for a, b in zip(mesh_sizes, mesh_sizes[1:])), "Mesh plan must strictly refine")
    return regions


def level_files(root, folder, record, declared, legacy, files, row, summary):
    if legacy:
        membership = declared["artifacts"]
        part = Path(membership["native_part"]["path"]).resolve()
        cwr = Path(membership["result_database"]["path"]).resolve()
        require(Path(membership["native_level_record"]["path"]).resolve() == record, f"{record}: wrong record")
    else:
        part, cwr = (local(root, declared[k]) for k in ("model", "cwr"))
        require(local(root, declared["record"]) == record and declared["input_sha256"] == summary["input_sha256"]
                and declared["request_sha256"] == summary["request_sha256"], f"{record}: belongs to another solve")
    for key, file, extension in (("model", part, ".sldprt"), ("cwr", cwr, ".cwr")):
        require(file.parent == folder and file in files and file.suffix.lower() == extension and files[file]["bytes"] > 0,
                f"{file}: missing or wrong level")
        native_path = Path(row[key])
        require(native_path.is_absolute() and Path(*native_path.parts[-len(file.relative_to(root).parts):]) == file.relative_to(root),
                f"{file}: native path differs")
        if legacy:
            require(native_path.resolve() == file, f"{file}: wrong original path")
    require(files[cwr]["sha256"] == row["cwr_sha256"], f"{cwr}: native digest mismatch")
    if not legacy:
        require(declared["cwr_sha256"] == files[cwr]["sha256"] and declared["model_sha256"] == files[part]["sha256"],
                f"{record}: sealed level digests differ")
    if summary.get("schema_version") == 2:
        require(row["model_sha256"] == files[part]["sha256"] and row["input_sha256"] == summary["input_sha256"]
                and row["request_sha256"] == summary["request_sha256"], f"{record}: native level provenance")
    return part, cwr


def measure(row, record, exp, volume_m3, mesh_size, regions):
    for key in ("solver_code", "mesh_quality", "elements", "nodes"):
        require(type(row[key]) is int, f"{record}: invalid {key}")
    require(row["solver_code"] == 0 and row["mesh_quality"] == 1 and row["elements"] > 0 and row["nodes"] > 0 and
            all(row[k] is False for k in ("large_displacement", "soft_spring", "inertial_relief")), f"{record}: solver or mesh")
    require(row["element_size_mm"] == mesh_size, f"{record}: mesh size")
    live = row["live"]
    require(live == row["reopened"] and live["face_nodes"] > 0 and live["node"] > 0, f"{record}: reopened measurements")
    require(type(live["face_nodes"]) is int and type(live["node"]) is int, f"{record}: invalid node identity")
    signed = number(live["value_mm"], "displacement")
    if "response_sign" in exp:
        sign = exp["response_sign"]
        require((sign == "negative" and signed < 0) or (sign == "positive" and signed > 0) or
                (sign == "zero" and signed == 0), f"{record}: unexpected displacement direction")
    require(len(live["node_xyz_m"]) == len(live["reaction_N"]) == 3, f"{record}: vector length")
    for k in ("node_xyz_m", "reaction_N"):
        for n in live[k]:
            number(n, k)
    material = row["material_readback"]
    for key, value in exp["material"].items():
        close(material[key], value, f"{record}: material.{key}", relative=1e-7, absolute=1e-8)
    vector(row["gravity_m_s2"], exp["gravity_m_s2"], "read-back gravity")
    close(row["volume_m3"], volume_m3, "CAD volume")
    for key, bounds in (("fixed_face", row["fixed_box_m"]), ("response_face", row["response_box_m"])):
        if key in regions:
            faces = regions[key]
            require(row[key+"_ids"] == exp[key]["face_ids"], f"{record}: {key} face identity differs")
            boxes = [face["box_m"] for face in faces]
            expected = [min(box[i] for box in boxes) for i in range(3)] + [max(box[i] for box in boxes) for i in range(3,6)]
            for actual, bound in zip(bounds,expected,strict=True):
                close(actual,bound,key,absolute=1e-7)
            area_key = key.replace("_face","_area_m2")
            close(row[area_key],sum(f["area_m2"] for f in faces),f"{record}: {key} area",relative=1e-7)
            if key == "response_face":
                require(any(all(box[i]-1e-7 <= point <= box[i+3]+1e-7 for i,point in enumerate(live["node_xyz_m"]))
                            for box in boxes), "Control position is outside the approved face bounds")
            continue
        axis = "XYZ".index(exp[key]["axis"])
        coord = exp[key]["coordinate_m"]
        require(len(bounds) == 6, f"{key}: face bounds")
        for j in (axis, axis+3):
            close(bounds[j], coord, key, absolute=1e-7)
        if key == "response_face":
            close(live["node_xyz_m"][axis], coord, "control position", absolute=1e-7)
    weight = [a * row["volume_m3"] * material["density_kg_m3"] for a in exp["gravity_m_s2"]]
    require(row["volume_m3"] > 0 and material["density_kg_m3"] > 0 and math.hypot(*weight) > 0, "Missing body force scale")
    vector(row["body_force_N"], weight, "body force")
    residual = math.dist(live["reaction_N"], [-v for v in weight]) / math.hypot(*weight)
    close(row["force_residual_ratio"], residual, "force residual")
    return dict(mesh_mm=mesh_size, nodes=row["nodes"], elements=row["elements"], signed_value_mm=signed,
                control_node=live["node"], face_nodes=live["face_nodes"], node_xyz_m=live["node_xyz_m"],
                reaction_N=live["reaction_N"], body_force_N=weight, force_residual_ratio=residual)


def check_submission(seal, legacy, exp, last, change, passed):
    signed = last["signed_value_mm"]
    residual = last["force_residual_ratio"]
    final = seal["final_result"]
    value = metric_mode(signed, exp["value_mode"], exp["extreme"])
    if legacy:
        require((exp["component"], exp["extreme"], exp["value_mode"]) == ("Y", "min", "negative_magnitude"),
                "Legacy UY submission has a different metric")
        exact(final["signed_min_UY_mm"], signed, "sealed signed UY")
        exact(final["downward_magnitude_mm"], value, "sealed downward magnitude")
        vector(final["support_reaction_xyz_N"], last["reaction_N"], "sealed reaction")
        vector(final["global_undeformed_xyz_m"], last["node_xyz_m"], "sealed position")
        vector(final["global_undeformed_xyz_mm"], [1000*x for x in last["node_xyz_m"]], "sealed position mm")
        vector(final["self_weight_xyz_N"], last["body_force_N"], "sealed body force")
        balance_pct, change_pct = final["force_balance_residual_percent"], final["adjacent_mesh_change_percent"]
    else:
        require(seal["gates"]["valid"] is passed and seal["engineering_requirement"] == "not_specified",
                "Sealed numerical or engineering status disagrees")
        check_change(seal["gates"]["mesh_relative_change"], change, "sealed gate change")
        for key in ("unit", "component", "extreme", "value_mode"):
            require(final[key] == exp[key], f"Sealed {key} mismatch")
        if exp["component"]=="projection":
            vector(final["direction"],exp["direction"],"sealed projection direction")
        exact(final["signed_value_mm"], signed, "sealed signed displacement")
        exact(final["value_mm"], value, "sealed reported displacement")
        vector(final["reaction_N"], last["reaction_N"], "sealed reaction")
        vector(final["node_xyz_m"], last["node_xyz_m"], "sealed position")
        vector(final["node_xyz_mm"], [1000*x for x in last["node_xyz_m"]], "sealed position mm")
        vector(final["body_force_N"], last["body_force_N"], "sealed body force")
        require(final["face_nodes"] == last["face_nodes"], "Sealed face node count")
        close(final["force_residual_ratio"], residual, "sealed force ratio")
        check_change(final["mesh_relative_change"], change, "sealed mesh ratio")
        balance_pct, change_pct = final["force_residual_percent"], final["mesh_change_percent"]
    require(final["control_node"] == last["control_node"], "Sealed control node")
    close(balance_pct, 100*residual, "sealed force percentage")
    check_change(change_pct, change, "sealed mesh percentage", scale=100)
    return value


def verify_submission(args, case, *, seal=None):
    if seal is None:
        seal = read_json(args.seal, args.seal_sha256)
    require(case["schema_version"] == 1, "Unsupported grading case")
    exp = case["expected"]
    inputs = case["inputs"]
    root = args.run_dir.resolve()
    require(root.is_dir(), f"Missing run directory: {root}")
    legacy, files, summary_path, inspection_path = index_seal(seal, root, inputs)
    summary = read_json(summary_path, files[summary_path]["sha256"])
    inspection = read_json(inspection_path, files[inspection_path]["sha256"])
    request_path = summary_path.parent / "request.json"
    require(request_path in files, "Missing sealed request")
    request = read_json(request_path, summary["request_sha256"])
    require(summary["request_sha256"].lower() == files[request_path]["sha256"].lower(), "Wrong frozen request")
    model = Path(inputs["model"]["path"]).resolve()
    require(Path(request["model"]).resolve() == model == Path(inspection["model"]).resolve(), "Wrong input model")
    require(summary["input_sha256"].lower() == inspection["sha256"].lower() == inputs["model"]["sha256"].lower(),
            "Input revision mismatch")
    require(inspection["studies"] == [] and len(inspection["bodies"]) == 1, "Unsupported source study/body count")
    regions = check_request(request, summary, inspection, exp)
    mesh_sizes = request["mesh_mm"]
    if summary.get("provenance_sha256") is not None:
        proof = summary_path.parent / "provenance.json"
        require(proof in files and files[proof]["sha256"] == summary["provenance_sha256"], "Missing frozen plan provenance")
        provenance = read_json(proof, summary["provenance_sha256"])
        require(provenance["request_sha256"] == summary["request_sha256"] and provenance["value_mode"] == exp["value_mode"] and
                provenance["inspection_sha256"] == files[inspection_path]["sha256"], "Plan provenance scope mismatch")
    require(2 <= len(summary["levels"]) <= len(mesh_sizes), "Wrong number of levels")
    declared_levels = seal["mesh_levels"] if legacy else seal["levels"]
    require(len(declared_levels) == len(summary["levels"]), "Seal and summary level counts differ")
    rows = []
    passed = False
    change = None
    for i, (row, declared) in enumerate(zip(summary["levels"], declared_levels), 1):
        require(not passed, f"Unexpected level after first passing pair: {i}")
        folder = summary_path.parent / f"level-{i}"
        record = folder / "level.json"
        require(record in files and read_json(record, files[record]["sha256"]) == row, f"{record}: differs from summary")
        part, cwr = level_files(root, folder, record, declared, legacy, files, row, summary)
        original_folder = Path(row["model"]).parent.parent
        require(Path(row["cwr"]).parent.parent == original_folder, f"{record}: inconsistent original directories")
        if i == 1:
            original_solve = original_folder
        require(original_folder == original_solve, f"{record}: mixed run roots")
        measured = measure(row, record, exp, inspection["bodies"][0]["volume_m3"], mesh_sizes[i-1], regions)
        measured.update(level=i, model=str(part.relative_to(root)), cwr=str(cwr.relative_to(root)), cwr_sha256=row["cwr_sha256"])
        signed = measured["signed_value_mm"]
        residual = measured["force_residual_ratio"]
        if rows:
            prev = rows[-1]
            refined = row["nodes"] > prev["nodes"] and row["elements"] > prev["elements"]
            change = abs(signed - prev["signed_value_mm"]) / abs(signed) if refined and signed else None
            passed = (change is not None and change <= request["mesh_rel_tol"] and
                      max(residual, prev["force_residual_ratio"]) <= request["balance_rel_tol"])
        rows.append(measured)
    require(summary["valid"] is passed, "Independent numerical gates disagree with the summary")
    require(passed or len(rows) == len(mesh_sizes), "Incomplete solve with unpassed numerical gates")
    check_change(summary["mesh_relative_change"], change, "adjacent mesh change")
    value = check_submission(seal, legacy, exp, rows[-1], change, passed)
    return dict(ok=True, numerically_valid=passed, rows=rows, signed_value_mm=signed, value_mm=value,
                mesh_change_ratio=change, engineering_requirement="not_specified",
                seal_sha256=args.seal_sha256.lower(), case_sha256=args.case_sha256.lower())


def verified_observation(case, verified):
    """Describe the metric and conditions bound by the single-solid verifier."""
    exp = case["expected"]

    def face(key, kind):
        if "face_ids" in exp[key]:
            return dict(kind="cad_face_region",face_ids=exp[key]["face_ids"])
        return dict(kind=kind, **{field: exp[key][field] for field in ("axis", "side", "coordinate_m")})

    projection = {"direction":exp["direction"]} if exp["component"]=="projection" else {}
    return dict(
        model=dict(sha256=case["inputs"]["model"]["sha256"].lower(), configuration=exp["configuration"],
                   representation="solid"),
        load_case=dict(analysis_type="linear_static", result_step=1, material=exp["material"],
                       restraints=[face("fixed_face", "fixed_face")],
                       loads=[dict(kind="gravity", frame="model_global", vector_m_s2=exp["gravity_m_s2"])],
                       connections=[]),
        metric=dict(quantity="displacement", component=exp["component"], aggregation=exp["extreme"],
                    sampling="nodal", frame="model_global", region=face("response_face", "planar_face"),
                    surface="not_applicable", value_mode=exp["value_mode"], unit=exp["unit"], **projection),
        numerically_valid=verified["numerically_valid"], value=verified["value_mm"],
    )


def saved_face(selection):
    if not isinstance(selection, dict) or selection.get("kind") != "face":
        return None
    face = {key: selection.get(key) for key in ("kind", "feature", "surface", "area_m2", "box_m")}
    if face["surface"] == "plane":
        face["normal"] = selection.get("normal")
    return face


def saved_material(body):
    if not isinstance(body, dict) or body.get("model_type") != "swsMaterialModelTypeLinearElasticIsotropic":
        return None
    material = dict(body=body.get("body"), model_type=body["model_type"])
    properties = body.get("properties_SI") or {}
    for field, key in (("young_pa", "EX"), ("poisson", "NUXY"), ("density_kg_m3", "DENS")):
        prop = properties.get(key) or {}
        material[field] = prop.get("value") if prop.get("temperature_curve") is False else None
    return material


def saved_load_case(definition, step):
    materials = definition.get("materials") or []
    boundaries = definition.get("boundaries")
    contact_counts = tuple(definition.get(key) for key in ("contact_sets", "component_contacts"))
    options = {key: definition.get(key) for key in ("soft_springs", "inertial_relief")}
    # The readback has option codes for imported loads. A nonzero code needs the underlying field.
    for key in ("thermal_results", "flow_pressure"):
        options[key] = 0 if definition.get(key) == 0 else None
    scope = dict(analysis_type="linear_static" if definition.get("large_displacement") is False else None,
                 result_step=step, material=[saved_material(body) for body in materials] or None,
                 connections=[] if contact_counts == (0, 0) else None, options=options,
                 loads=None, restraints=None)
    if boundaries is None:
        return scope

    scope.update(loads=[], restraints=[])
    unexpanded = []
    for item in boundaries:
        raw = item.get("parameters") or {}
        kind = raw.get("kind")
        if kind not in SAVED_BOUNDARY_PARAMETERS:
            unexpanded.append(dict(native_type=item.get("type_code"), definition=None))
            continue
        parameters = {key: raw.get(key) for key in SAVED_BOUNDARY_PARAMETERS[kind]}
        boundary = dict(kind=kind, state_raw=item.get("state_raw"), parameters=parameters,
                        selected=[saved_face(face) for face in item.get("selected") or []] or None)
        if "reference" not in item or item["reference"] is not None:
            boundary["reference"] = saved_face(item.get("reference"))
        if kind == "force" or "direction_raw" not in item or item["direction_raw"] is not None:
            boundary["direction_raw"] = item.get("direction_raw")
        if kind == "force" and parameters["nonuniform"] is not False:
            boundary["distribution"] = None
        scope["loads" if kind == "force" else "restraints"].append(boundary)
    if unexpanded:
        scope["unexpanded_boundaries"] = unexpanded
    return scope


def verify_saved_submission(args, seal, case):
    require(type(case["schema_version"]) is int and case["schema_version"] == 1, "Unsupported saved-study grading case")
    require(case.get("criterion") is None and not getattr(args, "criterion", None),
            "Use --reference for saved-study grading")
    metric_key = case["expected"]["metric"]
    require(metric_key in SAVED_METRICS, f"Unsupported saved-study metric: {metric_key}")
    inputs = case["inputs"]
    require(set(inputs) == {"model", "request"}, "Approve the saved study's source model and original request")
    model = Path(inputs["model"]["path"]).resolve()
    model_hash = inputs["model"]["sha256"].lower()
    request_path = Path(inputs["request"]["path"]).resolve()
    request = read_json(request_path, inputs["request"]["sha256"])
    require(Path(request["model"]).resolve() == model, "Saved-study request uses a different source model")

    root = args.run_dir.resolve()
    runner = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/sw-static.ps1"
    verified = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(runner), "-Action", "verify",
         "-InputFile", str(args.seal.resolve()), "-RunDirectory", str(root), "-InputsFile", str(request_path),
         "-ExpectedSha256", args.seal_sha256],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    require(verified.returncode == 0,
            verified.stderr.strip() or verified.stdout.strip() or "Saved-study verification failed")
    verification = json.loads(verified.stdout)
    require(verification["ok"] is True and verification["source_sha256"].lower() == model_hash,
            "Saved-study verification or approved model digest differs")

    files = {row["path"]: row for row in seal["files"]}
    require(files["request.json"]["sha256"].lower() == inputs["request"]["sha256"].lower(),
            "Sealed request differs from the approved inputs")

    def record(name):
        return read_json(local(root, name), files[name]["sha256"])

    summary, definition, reopened, mesh = (record(name) for name in
                                          ("rerun.json", "definition.json", "reopened.json", "mesh.json"))
    cwr = files[summary["cwr"]]
    require(cwr["length"] > 0 and files[summary["model"]]["length"] > 0 and mesh.get("failed") is not True,
            "Empty native artifact or failed mesh")
    step, frame = summary.get("step"), summary.get("component_frame")
    require(step is None or type(step) is int and step == 1, "Unsupported saved-study result step")
    require(frame in (None, "model_global"), "Unsupported saved-study result frame")
    if mesh.get("mesh_only_cwr_sha256") is not None:
        require(mesh["mesh_only_cwr_sha256"].lower() != cwr["sha256"].lower(), "CWR did not change after meshing")
    if mesh.get("scale") is not None:
        close(mesh["scale"], request.get("mesh_scale", 1), "saved mesh scale")

    peak = reopened[metric_key]
    value = number(peak["value"], metric_key)
    require(value >= 0 and type(peak["node"]) is int and peak["node"] > 0, "Invalid saved maximum")
    quantity, component, unit = SAVED_METRICS[metric_key]
    metric = dict(quantity=quantity, component=component, unit=unit, frame=frame,
                  aggregation="max", sampling="nodal", region=dict(kind="whole_model"),
                  surface="not_applicable", value_mode="magnitude")
    if quantity == "stress":
        metric["extraction"] = "ICWResults.GetMinMaxStress"
    observation = dict(
        model=dict(sha256=model_hash, configuration=summary["configuration"], study=summary["study"],
                   representation="solid"),
        load_case=saved_load_case(definition, step), metric=metric,
        numerically_valid=True, value=value,
    )
    result = dict(
        ok=True, evidence_verified=True, native_replay="passed", numerically_valid=True, numerical_scope="native_replay",
        mesh_convergence=summary.get("mesh_convergence"), engineering_requirement="not_specified",
        measurement=dict(field=metric_key, node=peak["node"], xyz_m=peak["xyz_m"]),
        solver_listing=verification["solver_listing"], support_reopen_matched=verification["support_reopen_matched"],
        evidence_refs=dict(request=files["request.json"], definition=files["definition.json"],
                           reopened=files["reopened.json"], summary=files["rerun.json"],
                           mesh=files["mesh.json"], cwr=cwr),
        seal_sha256=args.seal_sha256.lower(), case_sha256=args.case_sha256.lower(),
    )
    return result, observation


def shell_region(actual, rule, *, straight=False):
    identity = ("edge_ids",) if rule["kind"]=="cad_edges" else ("axis","coordinate_mm","band_mm")
    for key in ("kind", *identity):
        require(actual[key] == rule[key], f"Shell region {key} disagrees with approved rule")
    edges = actual["edges"]
    require(len(edges) == actual["edge_count"] == rule["expected_edge_count"], "Shell region edge count differs")
    length = sum(number(edge["length_mm"], "edge length") for edge in edges)
    close(actual["length_mm"], length, "shell region length")
    require(abs(length - rule["expected_length_mm"]) <= rule["length_tol_mm"], "Shell region length exceeds its tolerance")
    if straight:
        require(len(edges) == 1 and edges[0]["straight"] is True, "Load requires one verified straight free edge")
    region = ("edge_ids",) if rule["kind"]=="cad_edges" else ("axis","coordinate_mm")
    return {key: actual[key] for key in ("kind", *region, "edge_count", "length_mm")}


def shell_scope(model_hash, request, definition):
    for key in ("configuration", "analysis_type", "load_step", "result_step", "midsurface_source",
                "thickness_mm", "thickness_source", "material", "connections"):
        require(definition[key] == request[key], f"Native shell definition differs in {key}")
    metric=dict(definition["metric"])
    direction=metric.pop("direction",None)
    approved_metric=dict(request["metric"])
    approved_direction=approved_metric.pop("direction",None)
    require(metric==approved_metric,"Native shell metric definition differs.")
    if approved_direction is not None:
        vector(direction,approved_direction,"native shell projection")
        metric["direction"]=approved_direction
    else:
        require(direction is None,"Unexpected native shell projection.")
    require(definition["study"] == "StaticShellBending" and definition["native_analysis_type"] == 0
            and definition["formulation"] == "thin" and definition["offset"] == "middle"
            and definition["shell_definitions"] > 0 and definition["surface_area_m2"] > 0
            and all(definition[key] is False for key in ("large_displacement", "soft_spring", "inertial_relief")),
            "Native shell analysis options or formulation differ")
    require(request["analysis_type"] == "linear_static" and request["load_step"] == request["result_step"] == 1
            and request["connections"] == [], "Unsupported shell analysis step or connection")
    restraints = []
    require(len(definition["restraints"]) == len(request["restraints"]) > 0, "Native shell restraint count differs")
    translations, rotations = ["UX", "UY", "UZ"], ["RX", "RY", "RZ"]
    for actual, rule in zip(definition["restraints"], request["restraints"]):
        kind = actual["kind"]
        require(kind == rule["kind"] and kind in {"fixed", "immovable"} and actual["frame"] == "model_global",
                "Native shell restraint type or frame differs")
        fixed = kind == "fixed"
        require(actual["native_type"] == (0 if fixed else 1) and
                actual["constrained_dofs"] == (translations + rotations if fixed else translations) and
                actual["free_dofs"] == ([] if fixed else rotations), "Native shell support degrees of freedom differ")
        restraints.append({key: actual[key] for key in ("kind", "frame", "constrained_dofs", "free_dofs")}
                          | {"region": shell_region(actual["region"], rule["region"])})
    load = definition["load"]
    require(load["kind"] == "edge_total_force" and load["native_type"] == 0
            and load["distribution"] == "uniform" and load["frame"] == "model_global" and load["reference_plane"],
            "Native shell load definition differs")
    force_scope = {key: load[key] for key in ("kind", "frame", "distribution")}
    require(all(value == request["load"][key] for key, value in force_scope.items()), "Native shell force differs")
    vector(load["force_N"],request["load"]["force_N"],"native shell load")
    force_scope["force_N"]=request["load"]["force_N"]
    force_scope["region"] = shell_region(load["region"], request["load"]["region"], straight=True)
    require(metric["quantity"] == "displacement" and metric["aggregation"] in {"min", "max"}
            and metric["frame"] == "model_global" and metric["sampling"] == "nodal" and metric["surface"] == "midsurface"
            and metric["value_mode"] == "signed" and metric["unit"] == "mm", "Unsupported shell metric")
    metric["region"] = shell_region(definition["probe_region"], metric["region"])
    return dict(
        model=dict(sha256=model_hash, representation="thin_shell", **{key: definition[key] for key in
                   ("configuration", "offset", "midsurface_source", "thickness_mm", "thickness_source")}),
        load_case=dict(analysis_type="linear_static", load_step=1, result_step=1, connections=[], restraints=restraints,
                       loads=[force_scope], material={key: definition["material"][key] for key in
                              ("young_pa", "poisson", "density_kg_m3")}),
        metric=metric,
    )


def verify_shell_control_region(readback, rule, region):
    point = readback["xyz_m"]
    if rule["kind"] == "free_edge_band":
        axis = "XYZ".index(rule["axis"])
        require(abs(1000*point[axis]-rule["coordinate_mm"])<=rule["band_mm"]+1e-5,
                "Shell control node is outside the approved region")
        return
    require(rule["kind"]=="cad_edges" and readback["node_method"]=="native associations of approved CAD edges",
            "The CAD edge control node must come from a native edge association")
    shell_region(region,rule)
    if all(edge["straight"] is True for edge in region["edges"]):
        for edge in region["edges"]:
            start,end = edge["start_m"],edge["end_m"]
            span = [b-a for a,b in zip(start,end,strict=True)]
            squared_length = sum(x*x for x in span)
            require(squared_length>0,"Degenerate straight CAD edge")
            along = sum((p-a)*d for p,a,d in zip(point,start,span,strict=True))/squared_length
            nearest = [a+min(1.,max(0.,along))*d for a,d in zip(start,span,strict=True)]
            if math.dist(point,nearest)<=1e-7:
                return
        raise ValueError("Shell control node is outside the approved CAD edges")


def verify_shell_submission(args, seal, case):
    """Replay the mesh and force gates from the sealed native records without COM."""
    kind = "static_shell_bending_seal"
    require(case["kind"] == "shell_bending" and case["schema_version"] == 1, "Unsupported shell grading case")
    root = args.run_dir.resolve()
    inputs = case["inputs"]
    legacy, files, summary_path, _ = index_seal(seal, root, inputs, kind=kind)
    require(not legacy, "Shell bending requires a versioned seal")

    def record(path):
        require(path in files, f"Missing sealed evidence: {path}")
        return read_json(path, files[path]["sha256"])

    summary = record(summary_path)
    request_path = summary_path.parent / "request.json"
    request = record(request_path)
    model_hash = inputs["model"]["sha256"].lower()
    request_hash = files[request_path]["sha256"].lower()
    require(summary["kind"] == request["kind"] == "shell_bending" and
            summary["schema_version"] == request["schema_version"] == 1 and
            summary["input_sha256"] == request["model_sha256"].lower() == model_hash and
            summary["request_sha256"] == inputs["request"]["sha256"].lower() == request_hash,
            "Shell run differs from its approved model or request")
    mesh_sizes = request["mesh_mm"]
    require(2 <= len(seal["levels"]) == summary["level_count"] <= len(mesh_sizes)
            and all(a > b > 0 for a, b in zip(mesh_sizes, mesh_sizes[1:])), "Invalid shell mesh ladder")
    expected = case["expected"]
    for key in ("mesh_rel_tol", "balance_rel_tol"):
        require(0 < number(request[key], key) <= number(expected[key], key) < 1, f"Shell gate {key} is too loose")

    rows, original_roots = [], set()
    passed, change, definition, stop = False, None, None, None
    for i, declared in enumerate(seal["levels"], 1):
        require(not passed, "Unexpected shell level after the first passing pair")
        folder = summary_path.parent / f"level-{i}"
        path = folder / "level.json"
        require(local(root, declared["record"]) == path, "Shell level points outside its folder")
        row = record(path)
        require(row["kind"] == "shell_bending_level" and row["solver_code"] == 0 and row["mesh_quality"] == 1
                and row["request_sha256"] == request_hash and row["input_sha256"] == model_hash
                and type(row["nodes"]) is type(row["elements"]) is int and row["nodes"] > 0 and row["elements"] > 0,
                "Invalid shell mesh or solve")
        close(row["element_size_mm"], mesh_sizes[i-1], "shell mesh size")
        for key, extension in (("model", ".sldprt"), ("cwr", ".cwr")):
            original = Path(row[key])
            file = local(root, declared[key])
            require(original.is_absolute() and file == folder / original.name and file.suffix.lower() == extension
                    and original.parent.name == folder.name and file in files and files[file]["bytes"] > 0
                    and files[file]["sha256"] == row[key + "_sha256"], f"Shell {key} fingerprint or location differs")
            original_roots.add(original.parent.parent)
        require(len(original_roots) == 1, "Mixed shell run roots")
        definition_path = folder / "definition.json"
        require(local(root, declared["definition"]) == definition_path, "Shell definition is outside its level")
        current = record(definition_path)
        require(files[definition_path]["sha256"] == row["definition_sha256"], "Shell definition fingerprint differs")
        if definition is None:
            definition = current
        require(definition == current, "Shell physical definition changed between mesh levels")
        mesh = record(folder / "mesh.json")
        require(all(mesh[key] == row[key] for key in ("nodes", "elements", "mesh_quality", "element_size_mm"))
                and mesh["mesh_only_cwr_sha256"] != row["cwr_sha256"], "Shell mesh record or final CWR differs")
        live, readback = row["live"], row["reopened"]
        require(record(folder / "live.json") == live and all(live[key] == readback[key] for key in
                ("node", "region_nodes", "support_nodes", "node_method")), "Live and reopened shell regions differ")
        require(all(type(readback[key]) is int and readback[key] > 0 for key in ("node", "region_nodes", "support_nodes")),
                "Invalid shell control node or region counts")
        for key in ("xyz_m", "u_mm", "reaction_N", "reaction_moment_about_origin_Nm"):
            require(len(readback[key]) == 3, f"Shell field {key} must define three components")
            vector(live[key], readback[key], "shell live/reopen " + key)
        signed = number(readback["value_mm"], "shell signed component")
        close(live["value_mm"], signed, "shell live/reopen displacement")
        metric = request["metric"]
        component=metric["component"]
        if component=="projection":
            direction=metric["direction"]
            require(len(direction)==3 and abs(math.hypot(*direction)-1)<1e-8,"Invalid unit direction in shell projection")
            reconstructed=math.fsum(u*v for u,v in zip(readback["u_mm"],direction,strict=True))
        else:
            require(component in ("X","Y","Z") and "direction" not in metric,"Invalid shell displacement component")
            reconstructed=readback["u_mm"]["XYZ".index(component)]
        close(signed,reconstructed,"shell signed component")
        verify_shell_control_region(readback,metric["region"],current["probe_region"])
        vmax = number(readback["global_ures_mm"]["value"], "shell global URES")
        support_motion = number(readback["max_support_translation_mm"], "shell support translation")
        close(live["max_support_translation_mm"], support_motion, "shell live/reopen support translation")
        require(0 <= support_motion <= 1e-7 + 1e-6*vmax, "Shell support translation is nonzero")
        force = request["load"]["force_N"]
        vector(row["applied_force_N"], force, "applied shell force")
        denominator = math.hypot(*force)
        require(denominator > 0, "Applied shell force is zero")
        residual = math.hypot(*(a+b for a, b in zip(readback["reaction_N"], force))) / denominator
        close(row["force_residual_ratio"], residual, "shell force residual")
        if rows:
            previous = rows[-1]
            if row["nodes"] > previous["nodes"] and row["elements"] > previous["elements"]:
                old_value = previous["signed_value_mm"]
                change = abs(signed-old_value)/abs(signed) if signed else (0 if not old_value else None)
                passed = (change is not None and change <= request["mesh_rel_tol"]
                          and max(residual, previous["force_residual_ratio"]) <= request["balance_rel_tol"])
                stop = "mesh_and_balance_passed" if passed else "mesh_or_balance_tolerance_exceeded"
            else:
                change, stop = None, "mesh_counts_did_not_refine"
        rows.append(dict(level=i, nodes=row["nodes"], elements=row["elements"], element_size_mm=mesh_sizes[i-1],
                         control_node=readback["node"], xyz_m=readback["xyz_m"], region_nodes=readback["region_nodes"],
                         support_nodes=readback["support_nodes"], signed_value_mm=signed, reaction_N=readback["reaction_N"],
                         reaction_moment_about_origin_Nm=readback["reaction_moment_about_origin_Nm"],
                         force_residual_ratio=residual, cwr=declared["cwr"], cwr_sha256=row["cwr_sha256"]))
    for gates in (seal["gates"], summary["gates"]):
        require(gates["valid"] is passed and gates["stop_reason"] == stop, "Independent shell gates disagree")
        check_change(gates["mesh_relative_change"], change, "shell adjacent mesh change")
    require(passed or len(rows) == len(mesh_sizes), "Incomplete shell mesh sequence")
    observation = dict(shell_scope(model_hash, request, definition), numerically_valid=passed, value=signed)
    result = dict(ok=True, numerically_valid=passed, rows=rows, signed_value_mm=signed, value_mm=signed,
                  mesh_change_ratio=change, engineering_requirement="not_specified",
                  seal_sha256=args.seal_sha256.lower(), case_sha256=args.case_sha256.lower())
    return result, observation


def recheck_static(args, seal, case):
    """Replay the matching static adapter, returning its measured scope and proven check IDs."""
    if seal.get("schema") == SAVED_STUDY_SCHEMA:
        require(case.get("kind") != "shell_bending", "A shell bending case requires a shell bending seal")
        out, observation = verify_saved_submission(args, seal, case)
    elif case.get("kind") == "shell_bending":
        out, observation = verify_shell_submission(args, seal, case)
    else:
        out = verify_submission(args, case, seal=seal)
        observation = verified_observation(case, out)
    exp = case["expected"]
    checks = STATIC_REQUIRED_CHECKS
    if seal.get("schema") == SAVED_STUDY_SCHEMA or case.get("kind") == "shell_bending" or "response_sign" not in exp:
        checks = checks - {"G3.direction_and_location_plausible"}
    if observation["numerically_valid"] is not True:
        checks = frozenset()
    return out, observation, checks


def grade(args):
    reference = getattr(args, "reference", None)
    if reference:
        reference = reference.resolve()
        require(reference not in {args.case.resolve(), args.seal.resolve()} and
                not reference.is_relative_to(args.run_dir.resolve()),
                "Place the independent reference outside the sealed run and use a separate physical case file")
    case = read_json(args.case, args.case_sha256)
    if reference:
        require(case.get("criterion") is None, "Use a physical case without a criterion with --reference")
        require(all(reference != Path(ref["path"]).resolve() for ref in case["inputs"].values()),
                "The independent reference cannot be an approved solve input")
    shell = case.get("kind") == "shell_bending"
    if shell:
        require(reference or args.criterion, "Shell bending grading requires an independent reference or versioned criterion")
    seal = read_json(args.seal, args.seal_sha256)
    saved_study = seal.get("schema") == SAVED_STUDY_SCHEMA
    out, observation, proven_checks = recheck_static(args, seal, case)
    if reference:
        frozen = read_json(reference, args.reference_sha256)
        require(type(frozen["schema_version"]) is int and frozen["schema_version"] == 1,
                "Unsupported independent reference version")
        return dict(out, evidence_verified=True, reference_sha256=args.reference_sha256.lower(),
                    **point_comparison(observation, frozen))

    if saved_study and not args.criterion:
        return dict(out, compliance="not_requested", within_reference=None, observation=observation)

    require(out["numerically_valid"], "Independent numerical gates did not pass")
    inputs = case["inputs"]
    value, unit = observation["value"], observation["metric"]["unit"]
    basis = "point"
    if args.criterion:
        frozen = read_json(args.criterion, args.criterion_sha256)
        if frozen.get("kind") == "criterion":
            metric = dict(observation["metric"])
            if "region_ref" in case["expected"]:
                metric["region_ref"] = case["expected"]["region_ref"]
            require(type(frozen["schema_version"]) is int and frozen["schema_version"] == 1 and
                    matches_metric(frozen["metric"], metric), "Criterion metric scope mismatch")
            case_id = case.get("evaluation_identity", {}).get("case_id", case.get("case_id"))
            require(case_id is None or frozen["case_id"] == case_id, "Separate criterion names another case")
            checks = set(frozen["required_checks"])
            require(checks and checks <= proven_checks, "Unsupported or unproven required checks in criterion")
            criterion = frozen["limit"]
            basis = frozen["decision_basis"]
            require(criterion is None or (isinstance(frozen["limit_source"], str) and frozen["limit_source"].strip()),
                    "A numerical limit needs a declared source")
        else:
            require(not (saved_study or shell), "This adapter requires a versioned metric criterion")
            criterion = frozen["criterion"]
        if "criterion" in case:
            require(criterion == case["criterion"], "Case disagrees with separately frozen criterion")
        for role, key in (("model", "input_part_sha256"), ("brief", "input_document_sha256")):
            if key in frozen:
                require(frozen[key].lower() == inputs[role]["sha256"].lower(), "Separate criterion has different inputs")
    else:
        criterion = case["criterion"]
    out.update(within_reference=None, compliance="not_requested", source=case.get("source"))
    if args.criterion:
        out["criterion_sha256"] = args.criterion_sha256.lower()
    if criterion is not None:
        decision = decide(criterion, value, basis)
        compliance = decision["compliance"] if decision["validity"] == "valid" else "indeterminate"
        out.update(compliance=compliance, validity=decision["validity"], reason_code=decision["reason_code"],
                   nominal_margin=decision["nominal_margin"], nominal_gap=decision["nominal_gap"], metric_unit=unit,
                   within_reference={"met": True, "unmet": False}.get(compliance))
        if unit == "mm":
            out.update(nominal_margin_mm=decision["nominal_margin"], nominal_gap_mm=decision["nominal_gap"])
        if criterion["op"] == "target" and unit == "mm":
            target = number(criterion["target"], "target")
            tolerance = max(criterion["absolute_tolerance"], criterion["relative_tolerance"] * abs(target))
            delta = value - target
            out.update(official_gt_mm=target, delta_mm=delta, relative_error_ratio=abs(delta/target) if target else None,
                       absolute_tolerance_mm=tolerance)
    return out


def read_verification(verification, expected_sha256):
    proof = read_json(verification, expected_sha256)
    require(type(proof["schema_version"]) is int and proof["schema_version"] == 1 and
            proof["inputs_verified"] is True and proof["native_reopen_verified"] is True,
            "Expected an independent verification of the inputs and native reopen")
    sealed = Path(proof["case_result"]).resolve()
    seal = read_json(sealed, proof["case_result_sha256"])
    require(seal["task_id"] == proof["task_id"] and seal["status"] == "sealed" and
            seal["input_manifest_sha256"].lower() == proof["input_manifest_sha256"].lower() and
            re.fullmatch(r"[0-9a-fA-F]{64}", proof["input_manifest_sha256"]),
            "The verification names another sealed input")
    return proof, sealed, seal


def compare_verified_metrics(args):
    """Score named observations from an independently pinned verification receipt."""
    verification = args.verification.resolve()
    proof, sealed, _ = read_verification(verification, args.verification_sha256)
    task_id = proof["task_id"]
    reference_path = args.reference.resolve()
    require(reference_path != verification and not reference_path.is_relative_to(sealed.parent) and
            not args.output.resolve().is_relative_to(sealed.parent), "Reference and comparison must stay outside the sealed attempt")
    ref = read_json(reference_path,args.reference_sha256)
    require(type(ref["schema_version"]) is int and ref["schema_version"]==1 and ref["task_id"]==task_id,
            "The reference package names another case")
    actual, expected = proof["observations"], ref["metrics"]
    require(isinstance(actual,dict) and isinstance(expected,dict) and expected and actual.keys()==expected.keys(),
            "Verified and reference metric IDs differ")
    verified = proof["physical_checks_passed"] is True
    results = {key: point_comparison(actual[key] if verified else dict(actual[key],numerically_valid=False),item)
               for key,item in expected.items()}
    verdicts = {item["compliance"] for item in results.values()}
    status = "unmet" if "unmet" in verdicts else "indeterminate" if "indeterminate" in verdicts else "met"
    return dict(schema_version=1,ok=True,task_id=task_id,review_key=args.review_key,
                compliance=status,numerical_status=status,independent_verification=verification.as_posix(),
                independent_verification_sha256=args.verification_sha256.lower(),
                case_result=sealed.as_posix(),case_result_sha256=proof["case_result_sha256"],
                reference_sha256=args.reference_sha256.lower(),physical_checks_passed=verified,metrics=results)


def write_report(output, out):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=output.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(out, f, ensure_ascii=False, allow_nan=False, indent=2)
        if os.name == "nt":
            tmp.rename(output)
        else:
            os.link(tmp, output)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    print(json.dumps(out, ensure_ascii=True, allow_nan=False))


def compare_main(argv):
    parser = argparse.ArgumentParser(description=compare_verified_metrics.__doc__)
    for key in ("verification","reference","output"):
        parser.add_argument("--"+key,type=Path,required=True)
    for key in ("verification-sha256","reference-sha256"):
        parser.add_argument("--"+key,required=True)
    parser.add_argument("--review-key")
    args = parser.parse_args(argv)
    try:
        out = compare_verified_metrics(args)
        write_report(args.output,out)
        return {"unmet":3,"indeterminate":4}.get(out["compliance"],0)
    except (ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
        print(str(exc),file=sys.stderr)
        return 2


def main():
    if sys.argv[1:2] == ["compare-metrics"]:
        return compare_main(sys.argv[2:])
    if sys.argv[1:2] == ["evaluate"]:
        if __package__:
            from .evaluate import main as evaluate_main
        else:
            from evaluate import main as evaluate_main
        return evaluate_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("seal", "case", "run-dir", "output"):
        parser.add_argument("--"+key, type=Path, required=True)
    for key in ("seal-sha256", "case-sha256"):
        parser.add_argument("--"+key, required=True)
    parser.add_argument("--criterion", type=Path, help="Additional independently frozen criterion file")
    parser.add_argument("--criterion-sha256")
    parser.add_argument("--reference", type=Path, help="Independent point reference, read after verification")
    parser.add_argument("--reference-sha256")
    args = parser.parse_args()
    if bool(args.criterion) != bool(args.criterion_sha256):
        parser.error("supply both --criterion and --criterion-sha256")
    if bool(args.reference) != bool(args.reference_sha256):
        parser.error("supply both --reference and --reference-sha256")
    if args.reference and args.criterion:
        parser.error("choose --reference or --criterion")
    try:
        out = grade(args)
        code = {"unmet": 3, "indeterminate": 4}.get(out["compliance"], 0)
    except (ValueError, KeyError, TypeError, OSError, IndexError, AttributeError, OverflowError) as exc:
        out = dict(ok=False, within_reference=None, error=str(exc))
        if args.reference:
            out["compliance"] = "indeterminate"
        code = 2
    try:
        write_report(args.output,out)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    sys.exit(main())
