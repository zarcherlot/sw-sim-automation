import copy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

if __package__:
    from .grade import digest
else:
    from grade import digest


ROOT = Path(__file__).resolve().parent
ASSET = ROOT / "cases/shell-bending"
TOOL = ROOT.parent / "skills/solidworks-static/scripts/sw-static.ps1"


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write(path, data):
    path.write_text(json.dumps(data, allow_nan=False), encoding="utf-8")


def bound_region(rule):
    x = rule["coordinate_mm"] / 1000
    edge = dict(start_m=[x, -0.02, 0], mid_parameter_m=[x, 0, 0], end_m=[x, 0.02, 0], length_mm=40, straight=True)
    return dict(kind=rule["kind"], axis=rule["axis"], coordinate_mm=rule["coordinate_mm"],
                band_mm=rule["band_mm"], edge_count=1, length_mm=40, edges=[edge])


@unittest.skipUnless(sys.platform == "win32" and shutil.which("pwsh"), "Windows offline CLI")
class ShellBendingEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.model = self.root / "midsurface.sldprt"
        self.model.write_bytes(b"test source")
        self.request = read(ASSET / "request.template.json")
        self.request.update(model=str(self.model), model_sha256=digest(self.model), configuration="Default", mesh_mm=[12, 6])
        self.reference = read(ASSET / "reference.template.json")
        self.reference["model"].update(sha256=digest(self.model), configuration="Default")
        self.summary = self.run_dir / "summary.json"
        self.request_path = self.root / "request.json"
        self.approved = self.root / "approved.json"
        self.case = self.root / "case.json"
        self.seal = self.root / "submission.json"
        self.reference_path = self.root / "reference.json"
        self.comparison = self.root / "comparison.json"

    def settings(self):
        r = self.request
        actual = {key: r[key] for key in ("configuration", "analysis_type", "midsurface_source", "thickness_mm",
                  "thickness_source", "material", "connections", "load_step", "result_step", "metric")}
        actual.update(study="StaticShellBending", native_analysis_type=0, mesh_type=2, shell_definitions=1,
                      face_count=1, surface_area_m2=0.0096, offset="middle", formulation="thin",
                      large_displacement=False, soft_spring=False, inertial_relief=False)
        actual["restraints"] = [
            dict(name=f"Fixed-{i}", kind=support["kind"], native_type=0, frame="model_global",
                 constrained_dofs=["UX", "UY", "UZ", "RX", "RY", "RZ"], free_dofs=[], region=bound_region(support["region"]))
            for i, support in enumerate(r["restraints"], 1)
        ]
        actual["load"] = dict(r["load"], name="Force-1", native_type=0, reference_plane="Front Plane",
                              region=bound_region(r["load"]["region"]))
        actual["probe_region"] = bound_region(r["metric"]["region"])
        return actual

    def prepare(self, *, force=8, reaction=None):
        reaction = force if reaction is None else reaction
        self.request["load"]["force_N"] = [0, 0, -force]
        write(self.request_path, self.request)
        approved_request = self.run_dir / "request.json"
        shutil.copyfile(self.request_path, approved_request)
        request_hash = digest(approved_request)
        inputs = {role: dict(path=str(file), sha256=digest(file))
                  for role, file in (("model", self.model), ("request", self.request_path))}
        write(self.approved, dict(inputs=inputs, value_mode="signed"))
        write(self.case, dict(kind="shell_bending", schema_version=1, inputs=inputs,
                              expected=dict(mesh_rel_tol=0.003, balance_rel_tol=0.005)))
        write(self.reference_path, self.reference)
        residual = abs(reaction - force) / force
        values = [-0.8225 * force / 8, -0.8228 * force / 8]
        change = abs(values[1]-values[0]) / abs(values[1])
        passed = change <= self.request["mesh_rel_tol"] and residual <= self.request["balance_rel_tol"]
        write(self.summary, dict(kind="shell_bending", schema_version=1, engineering_requirement="not_specified",
                                 request_sha256=request_hash, input_sha256=digest(self.model), level_count=2,
                                 gates=dict(valid=passed, mesh_relative_change=change, stop_reason=(
                                     "mesh_and_balance_passed" if passed else "mesh_or_balance_tolerance_exceeded"))))
        for i, (size, value) in enumerate(zip(self.request["mesh_mm"], values), 1):
            folder = self.run_dir / f"level-{i}"
            folder.mkdir()
            model, cwr = folder / "shell.sldprt", folder / "shell.CWR"
            model.write_bytes(b"test copy")
            cwr.write_bytes(bytes([i]))
            definition = folder / "definition.json"
            write(definition, self.settings())
            mesh = dict(element_size_mm=size, nodes=20*i, elements=10*i, mesh_quality=1)
            write(folder / "mesh.json", dict(mesh, mesh_only_cwr_sha256=None))
            xyz = [0.24, 0, 0]
            reading = dict(node=3, region_nodes=4, support_nodes=4, value_mm=value, max_support_translation_mm=0,
                           xyz_m=xyz, u_mm=[0, 0, value], reaction_N=[0, 0, reaction], node_method="native end-edge associations",
                           reaction_moment_about_origin_Nm=[0, -0.24 * reaction, 0],
                           global_ures_mm=dict(node=3, value=abs(value), xyz_m=xyz))
            write(folder / "live.json", reading)
            write(folder / "level.json", dict(
                mesh, kind="shell_bending_level", solver_code=0, input_sha256=digest(self.model), request_sha256=request_hash,
                definition_sha256=digest(definition), model=str(model), model_sha256=digest(model),
                cwr=str(cwr), cwr_sha256=digest(cwr), applied_force_N=[0, 0, -force],
                force_residual_ratio=residual, live=reading, reopened=reading,
            ))

    def invoke(self, args, code=0):
        out = subprocess.run([str(arg) for arg in args], capture_output=True, encoding="utf-8", errors="replace")
        self.assertEqual(out.returncode, code, out.stdout + out.stderr)
        return out

    def cli(self, action, input_path, *args, code=0):
        return self.invoke(["pwsh", "-NoProfile", "-File", TOOL, "-Action", action, "-InputFile", input_path,
                            "-RunDirectory", self.run_dir, *args], code)

    def seal_run(self):
        self.cli("seal", self.summary, "-InputsFile", self.approved, "-OutputFile", self.seal)

    def score(self, code=0):
        self.invoke([sys.executable, "-B", ROOT / "grade.py", "--case", self.case, "--case-sha256", digest(self.case),
                     "--seal", self.seal, "--seal-sha256", digest(self.seal), "--run-dir", self.run_dir,
                     "--reference", self.reference_path, "--reference-sha256", self.reference_hash,
                     "--output", self.comparison], code)
        return read(self.comparison)

    def test_seal_and_signed_reference(self):
        self.prepare()
        self.reference_hash = digest(self.reference_path)
        self.cli("check", self.summary)
        self.seal_run()
        self.cli("verify", self.seal, "-InputsFile", self.approved, "-ExpectedSha256", digest(self.seal))
        result = self.score()
        self.assertEqual(result["compliance"], "met")
        self.assertEqual(result["signed_value_mm"], -0.8228)
        self.assertEqual(result["observation"]["load_case"]["restraints"][0]["constrained_dofs"][-1], "RZ")

    def test_evaluate_replay_uses_approved_physical_case_for_each_run(self):
        def sealed_case(force, run_id):
            folder = self.root / f"{run_id}-{force}N"
            self.run_dir = folder / "run"
            self.run_dir.mkdir(parents=True)
            self.summary = self.run_dir / "summary.json"
            self.request_path, self.case, self.approved, self.seal = (folder / name for name in
                ("request.json", "case.json", "approved.json", "submission.json"))
            self.prepare(force=force)
            case = read(self.case)
            case["expected"]["region_ref"] = "tip"
            case.update(evaluation_identity=dict(case_id="service", design_revision="r1", run_id=run_id),
                        observation_id="tip")
            write(self.case, case)
            self.seal_run()
            return dict(case=dict(path=str(self.case), sha256=digest(self.case)),
                        seal=dict(path=str(self.seal), sha256=digest(self.seal)), run_directory=str(self.run_dir))

        primary = sealed_case(16, "primary")
        lighter = sealed_case(8, "primary")
        support = sealed_case(16, "support")
        lighter_support = sealed_case(8, "support")
        shared = dict(schema_version=1, contract_id="design", design_revision="r1")
        selection = self.root / "set.json"
        write(selection, dict(shared, kind="evaluation_set", case_runs=[dict(case_id="service",
              primary_run_id="primary", supporting_run_ids=["support"])]))
        metric = dict(self.reference["metric"], region_ref="tip")
        del metric["region"]
        criterion = dict(kind="criterion", schema_version=1, id="tip", case_id="service", metric=metric,
                         required_checks=["G2.reopened_value_matches"], decision_basis="point",
                         limit=dict(op="lower", lower=-1), limit_source="approved displacement limit")
        contract = self.root / "contract.json"
        approved = {key: row["case"]["sha256"] for key, row in (("primary", primary), ("support", support))}
        registry = self.root / "registry.json"
        for i, (actual, backing, bindings, code, reason) in enumerate((
            (primary, support, approved, 3, "OUTSIDE_LIMIT"),
            (lighter, support, approved, 4, "RUN_EVIDENCE_INVALID"),
            (primary, lighter_support, approved, 4, "RUN_EVIDENCE_INVALID"),
            (primary, support, {"primary": approved["primary"]}, 4, "APPROVED_INPUT_BINDING_MISSING"),
        )):
            with self.subTest(reason=reason, attempt=i):
                write(contract, dict(shared, case_models={"service": digest(self.model)}, criteria=[criterion],
                                     case_inputs={"service": {"replay_case_sha256": bindings}}))
                write(registry, dict(schema_version=1, runs=dict(primary=actual, support=backing)))
                output = self.root / f"verdict-{i}.json"
                self.invoke([sys.executable, "-B", ROOT / "grade.py", "evaluate", "--output", output,
                             "--evaluation-set", selection, "--evaluation-set-sha256", digest(selection),
                             "--contract", contract, "--contract-sha256", digest(contract), "--runs", registry,
                             "--runs-sha256", digest(registry)], code)
                self.assertEqual(read(output)["items"][0]["reason_code"], reason)

    def test_failed_force_balance_blocks_reference_judgment(self):
        self.prepare(reaction=7)
        self.reference_hash = digest(self.reference_path)
        self.cli("check", self.summary, code=3)
        self.seal_run()
        result = self.score(code=4)
        self.assertEqual(result["issues"][0]["reason"], "numerical_evidence_insufficient")

    def test_tampering_blocks_reference_read(self):
        self.prepare()
        self.reference_hash = digest(self.reference_path)
        self.seal_run()
        self.reference_path.unlink()
        (self.run_dir / "level-2/shell.CWR").write_bytes(b"changed after the seal")
        result = self.score(code=2)
        self.assertIn("shell.CWR", result["error"])
        self.assertNotIn("reference.json", result["error"])

    def test_reference_scope_requires_the_signed_shell_measurement(self):
        self.reference["metric"]["surface"] = "top"
        self.prepare()
        self.reference_hash = digest(self.reference_path)
        self.seal_run()
        result = self.score(code=4)
        self.assertEqual(result["issues"][0]["field"], "metric.surface")

    def test_unsupported_requests_are_rejected_by_the_shared_parser(self):
        self.prepare()
        invalid = (
            ("thickness_source", None, "Missing field: thickness_source"),
            ("result_step", 21, "result_step 1"),
            ("connections", [{"kind": "contact"}], "outside the supported single sheet"),
            ("load", dict(self.request["load"], kind="pressure"), "edge_total_force"),
            ("load", dict(self.request["load"], force_N=[0, 0, 0]), "nonzero force"),
            ("restraints", [dict(self.request["restraints"][0], kind="elastic")], "fixed and immovable"),
        )
        for key, value, error in invalid:
            with self.subTest(key=key, value=value):
                request = copy.deepcopy(self.request)
                if value is None:
                    request.pop(key)
                else:
                    request[key] = value
                write(self.run_dir / "request.json", request)
                self.assertIn(error, self.cli("check", self.summary, code=2).stderr)


if __name__ == "__main__":
    unittest.main()
