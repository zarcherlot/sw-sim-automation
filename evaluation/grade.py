"""Verify a sealed single-solid static run and grade it against a frozen reference."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile

if __package__:
    from .reference_comparison import point_comparison
else:
    from reference_comparison import point_comparison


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

    return json.loads(raw.decode("utf-8-sig"), parse_float=json_float, parse_constant=json_float)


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


def index_seal(seal, root, approved):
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
        require(seal["kind"] == "static_run_seal" and seal["schema_version"] == 1, "Unsupported seal")
        inputs = seal["inputs"]
        files = {local(root, name): ref for name, ref in seal["files"].items()}
        require(len(files) == len(seal["files"]), "Duplicate artifact path")
        summary = local(root, seal["summary"])
        inspection = local(root, seal["inspection"])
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
    require(summary in files and inspection in files, "Missing sealed summary or inspection")
    return legacy, files, summary, inspection


def metric_mode(signed, mode, extreme):
    if mode == "signed":
        return signed
    require((mode, extreme) in {("negative_magnitude", "min"), ("positive_magnitude", "max")},
            "Incompatible directional aggregation")
    return max(0, -signed if mode == "negative_magnitude" else signed)


def check_request(request, summary, inspection, exp):
    require(summary["unit"] == exp["unit"] == "mm", "Expected mm")
    require(exp["component"] in ("X", "Y", "Z") and exp["extreme"] in ("min", "max"), "Unknown requested metric")
    require(set(exp["material"]) == {"young_pa", "poisson", "density_kg_m3"}, "Incomplete frozen material")
    require(summary["engineering_requirement"] == "not_specified", "Unexpected engineering claim")
    require(len(exp["gravity_m_s2"]) == 3, "Expected a three-component gravity vector")
    for key in ("component", "extreme"):
        require(request[key] == summary[key] == exp[key], f"Wrong {key}")
    require(inspection["configuration"] == exp["configuration"] and
            (request.get("configuration") or exp["configuration"]) == exp["configuration"], "Wrong configuration")
    if request.get("configuration"):
        require(summary["configuration"] == exp["configuration"], "Summary configuration mismatch")
    else:
        require(inspection["configurations"] == [exp["configuration"]], "Ambiguous implicit configuration")
    for key in ("fixed_face", "response_face"):
        require(request[key] == {k: exp[key][k] for k in ("axis", "side")}, f"Wrong {key} selector")
    vector(request["gravity_m_s2"], exp["gravity_m_s2"], "gravity")
    for key, value in exp["material"].items():
        close(request["material"][key], value, f"requested material.{key}")
    for key, summary_key in (("mesh_rel_tol", "mesh_relative_tolerance"), ("balance_rel_tol", "balance_relative_tolerance")):
        require(0 < number(request[key], key) <= number(exp[key], key) and request[key] == summary[summary_key],
                f"Unapproved or inconsistent {key}")
    mesh_sizes = request["mesh_mm"]
    require(len(mesh_sizes) >= 2 and all(number(s, "mesh size") > 0 for s in mesh_sizes) and
            all(a > b for a, b in zip(mesh_sizes, mesh_sizes[1:])), "Mesh plan must strictly refine")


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


def measure(row, record, exp, volume_m3, mesh_size):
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


def verify_submission(args, case):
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
    check_request(request, summary, inspection, exp)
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
        measured = measure(row, record, exp, inspection["bodies"][0]["volume_m3"], mesh_sizes[i-1])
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
        return dict(kind=kind, **{field: exp[key][field] for field in ("axis", "side", "coordinate_m")})

    return dict(
        model=dict(sha256=case["inputs"]["model"]["sha256"].lower(), configuration=exp["configuration"],
                   representation="solid"),
        load_case=dict(analysis_type="linear_static", result_step=1, material=exp["material"],
                       restraints=[face("fixed_face", "fixed_face")],
                       loads=[dict(kind="gravity", frame="model_global", vector_m_s2=exp["gravity_m_s2"])],
                       connections=[]),
        metric=dict(quantity="displacement", component=exp["component"], aggregation=exp["extreme"],
                    sampling="nodal", frame="model_global", region=face("response_face", "planar_face"),
                    surface="not_applicable", value_mode=exp["value_mode"], unit=exp["unit"]),
        numerically_valid=verified["numerically_valid"], value=verified["value_mm"],
    )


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
    out = verify_submission(args, case)
    if reference:
        frozen = read_json(reference, args.reference_sha256)
        require(type(frozen["schema_version"]) is int and frozen["schema_version"] == 1,
                "Unsupported independent reference version")
        return dict(out, evidence_verified=True, reference_sha256=args.reference_sha256.lower(),
                    **point_comparison(verified_observation(case, out), frozen))

    require(out["numerically_valid"], "Independent numerical gates did not pass")
    exp, inputs = case["expected"], case["inputs"]
    value = out["value_mm"]
    if args.criterion:
        frozen = read_json(args.criterion, args.criterion_sha256)
        if frozen.get("kind") == "criterion":
            metric = frozen["metric"]
            aggregation = exp["extreme"] if exp["value_mode"] == "signed" else "max_downward"
            require(exp["value_mode"] == "signed" or (exp["value_mode"] == "negative_magnitude" and exp["component"] == "Y"),
                    "Unsupported directional convention in metric criterion")
            require(frozen["schema_version"] == 1 and frozen["decision_basis"] == "point" and
                    metric["quantity"] == "U"+exp["component"] and metric["unit"] == exp["unit"] and
                    metric["aggregation"] == aggregation and metric["sampling"] == "nodal" and metric["frame"] == "model_global" and
                    metric["region_ref"] == exp["region_ref"], "Criterion metric scope mismatch")
            implemented = {"G0.metric_and_conditions_defined", "G1.study_readback_matches", "G2.mesh_and_solve_ok",
                           "G2.results_from_current_run", "G2.reopened_value_matches", "G3.direction_and_location_plausible"}
            checks = set(frozen["required_checks"])
            require(checks and checks <= implemented, "Unsupported or missing required checks in criterion")
            if "G3.direction_and_location_plausible" in checks:
                require("response_sign" in exp, "Freeze an expected response_sign for the required direction check")
            criterion = frozen["limit"]
        else:
            criterion = frozen["criterion"]
        if "criterion" in case:
            require(criterion == case["criterion"], "Case disagrees with separately frozen criterion")
        for role, key in (("model", "input_part_sha256"), ("brief", "input_document_sha256")):
            if key in frozen:
                require(frozen[key].lower() == inputs[role]["sha256"].lower(), "Separate criterion has different inputs")
    else:
        criterion = case["criterion"]
    out.update(within_reference=None, compliance="not_requested", source=case["source"])
    if args.criterion:
        out["criterion_sha256"] = args.criterion_sha256.lower()
    if criterion is not None:
        require(criterion["op"] == "target", "Expected a point target criterion")
        target = number(criterion["target"], "target")
        absolute = number(criterion["absolute_tolerance"], "absolute_tolerance")
        relative = number(criterion["relative_tolerance"], "relative_tolerance")
        require(absolute >= 0 and relative >= 0, "Negative target tolerance")
        limit = max(absolute, relative * abs(target))
        delta = value - target
        within = abs(delta) <= limit
        out.update(official_gt_mm=target, delta_mm=delta, relative_error_ratio=abs(delta/target) if target else None,
                   absolute_tolerance_mm=limit, nominal_margin_mm=limit-abs(delta), within_reference=within,
                   compliance="met" if within else "unmet")
    return out


def main():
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
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=args.output.parent, delete=False) as f:
            tmp = Path(f.name)
            json.dump(out, f, ensure_ascii=False, allow_nan=False, indent=2)
        if os.name == "nt":
            tmp.rename(args.output)
        else:
            os.link(tmp, args.output)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    print(json.dumps(out, ensure_ascii=True, allow_nan=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
