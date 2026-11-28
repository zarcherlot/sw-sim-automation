"""Regression tests for the public offline CLI, using tiny synthetic evidence files."""
import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "skills/solidworks-static/scripts/sw-static.ps1"
GRADER = REPO / "evaluation/grade.py"


def write(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Workflow(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.run = self.work / "run"
        self.solve = self.run / "solve"
        self.inspect = self.run / "inspection/inspection.json"
        self.inspect.parent.mkdir(parents=True)
        self.solve.mkdir()
        self.model = self.work / "member.sldprt"
        self.model.write_bytes(b"synthetic source")
        self.summary = self.solve / "summary.json"
        self.seal = self.work / "sealed.json"
        self.approved = self.work / "inputs.json"
        self.case = self.work / "case.json"
        self.counter = 0
        material = dict(name="sample", young_pa=1000000000, poisson=.25, density_kg_m3=1)
        self.req = dict(model=str(self.model), configuration="Default", material=material,
                        fixed_face=dict(axis="Z", side="min"), response_face=dict(axis="Z", side="max"),
                        component="X", extreme="min", gravity_m_s2=[-8, 0, 0], mesh_mm=[2, 1],
                        mesh_rel_tol=.125, balance_rel_tol=.125)
        self.inputs = {"model": dict(path=str(self.model), sha256=sha(self.model))}
        write(self.approved, dict(inputs=self.inputs, value_mode="negative_magnitude"))
        body = dict(volume_m3=1, box_m=[0, 0, 0, 1, 1, 1], faces=[
            dict(planar=True, normal=[0, 0, -1], box_m=[0, 0, 0, 1, 1, 0], area_m2=1),
            dict(planar=True, normal=[0, 0, 1], box_m=[0, 0, 1, 1, 1, 1], area_m2=1)])
        write(self.inspect, dict(model=str(self.model), sha256=sha(self.model), configuration="Default",
                                 configurations=["Default"], studies=[], bodies=[body]))
        self.rows = []
        for i, value in enumerate((-.875, -1), 1):
            folder = self.solve / f"level-{i}"
            folder.mkdir()
            part = folder / f"work{i}.sldprt"
            cwr = folder / f"work{i}-Static.CWR"
            part.write_bytes(f"part {i}".encode())
            cwr.write_bytes(f"CWR {i}".encode())
            (folder / "PerformanceLog.txt").write_text("sample", encoding="utf-8")
            m = dict(value_mm=value, node=i, face_nodes=4, node_xyz_m=[0, 0, 1], reaction_N=[7, 0, 0])
            self.rows.append(dict(study="Static", model=str(part), cwr=str(cwr), cwr_sha256=sha(cwr),
                                  element_size_mm=self.req["mesh_mm"][i-1], volume_m3=1, nodes=i*20, elements=i*10,
                                  solver_code=0, mesh_quality=1, large_displacement=False, soft_spring=False,
                                  inertial_relief=False, fixed_box_m=body["faces"][0]["box_m"],
                                  response_box_m=body["faces"][1]["box_m"], body_force_N=[-8, 0, 0],
                                  fixed_area_m2=1, response_area_m2=1, gravity_m_s2=[-8, 0, 0],
                                  force_residual_ratio=.125, material_readback=material, live=m, reopened=copy.deepcopy(m)))
        exp = dict(configuration="Default", component="X", extreme="min", value_mode="negative_magnitude",
                   unit="mm", response_sign="negative", material={k: v for k, v in material.items() if k != "name"},
                   fixed_face=dict(axis="Z", side="min", coordinate_m=0),
                   response_face=dict(axis="Z", side="max", coordinate_m=1),
                   gravity_m_s2=[-8, 0, 0], mesh_rel_tol=.125, balance_rel_tol=.125)
        write(self.case, dict(schema_version=1, inputs=self.inputs, expected=exp, source="synthetic",
                              criterion=dict(op="target", target=0, absolute_tolerance=1, relative_tolerance=0)))
        self.persist()

    def persist(self, *, valid=True, change=.125):
        write(self.solve/"request.json", self.req)
        for i, row in enumerate(self.rows, 1):
            write(self.solve/f"level-{i}/level.json", row)
        write(self.summary, dict(configuration="Default", input_sha256=sha(self.model),
                                 request_sha256=sha(self.solve/"request.json"), component="X", extreme="min", unit="mm",
                                 mesh_relative_change=change, mesh_relative_tolerance=self.req["mesh_rel_tol"],
                                 balance_relative_tolerance=self.req["balance_rel_tol"], valid=valid,
                                 engineering_requirement="not_specified", levels=self.rows))

    def command(self, args, code=0):
        proc = subprocess.run([str(a) for a in args], capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
        return proc.stdout if code in (0, 3) or proc.stdout.strip() else proc.stderr

    def native(self, action, input_file, *, code=0, **kwargs):
        args = ["pwsh", "-NoProfile", "-File", CLI, "-Action", action, "-InputFile", input_file]
        for key, val in kwargs.items():
            args.extend(["-"+key, val])
        return self.command(args, code)

    def make_seal(self):
        return json.loads(self.native("seal", self.summary, RunDirectory=self.run, InputsFile=self.approved, OutputFile=self.seal))

    def verify(self, expected, *, root=None, code=0):
        return json.loads(self.native("verify", self.seal, InputsFile=self.approved, RunDirectory=root or self.run,
                                      ExpectedSha256=expected, code=code))

    def grade(self, *, code=0, optimized=False, extra=()):
        self.counter += 1
        output = self.work / f"comparison-{self.counter}.json"
        args = [sys.executable, "-B"]
        if optimized:
            args.append("-O")
        self.command(args + [GRADER, "--case", self.case, "--case-sha256", sha(self.case), "--seal", self.seal,
                             "--seal-sha256", sha(self.seal), "--run-dir", self.run, "--output", output, *extra], code)
        return read(output)

    def test_plan_converts_units_and_disambiguates(self):
        spec = dict(source_ref="fixture specification", value_mode="negative_magnitude",
                    material=dict(name="sample", young_modulus=dict(value=1, unit="GPa"), poisson=.25,
                                  density=dict(value=.001, unit="g/cm3")),
                    fixed_face=dict(axis="Z", at_mm=0), response_face=self.req["response_face"])
        for key in ("component", "extreme", "mesh_mm", "gravity_m_s2", "mesh_rel_tol", "balance_rel_tol"):
            spec[key] = self.req[key]
        source = self.work / "spec.json"
        plan = self.work / "plan"
        write(source, spec)
        self.native("plan", source, InspectionFile=self.inspect, OutputDirectory=plan)
        self.assertEqual(read(plan/"plan.json"), self.req)
        proof = read(plan/"provenance.json")
        self.assertEqual(proof["request_sha256"], sha(plan/"plan.json"))
        self.assertEqual(proof["original_spec"], spec)
        self.assertEqual(proof["matched_faces"]["fixed_face"]["coordinate_m"], 0)
        inspected = read(self.inspect)
        body = inspected["bodies"][0]
        body["extents_m"] = list(body["box_m"])
        body["box_m"][2] = -.01  # Approximate CAD boxes can extend past the true plane.
        body["faces"][0]["plane_point_m"] = [0, 0, 0]
        body["faces"][0]["box_m"][2] = -.01
        inspected["configurations"].append("Other")
        write(self.inspect, inspected)
        self.assertIn("configuration", self.native("plan", source, InspectionFile=self.inspect,
                                                    OutputDirectory=self.work/"needs-config", code=2))
        spec["configuration"] = "Default"
        write(source, spec)
        exact_plan = self.work/"exact"
        self.native("plan", source, InspectionFile=self.inspect, OutputDirectory=exact_plan)
        self.assertEqual(read(exact_plan/"plan.json"), self.req)
        spec["material"].pop("density")
        write(source, spec)
        self.assertIn("density", self.native("plan", source, InspectionFile=self.inspect, OutputDirectory=self.work/"missing", code=2))
        spec["material"]["density"] = dict(value=1, unit="kg/m3")
        write(source, spec)
        inspected = read(self.inspect)
        faces = inspected["bodies"][0]["faces"]
        faces.append(faces[0])
        write(self.inspect, inspected)
        self.assertIn("2 matching", self.native("plan", source, InspectionFile=self.inspect, OutputDirectory=self.work/"ambiguous", code=2))

    def test_gates_inclusive_zero_and_reopen(self):
        self.assertTrue(json.loads(self.native("check", self.summary))["valid"])
        for key, value in (("node_xyz_m", [0, .5, 1]), ("face_nodes", 5)):
            with self.subTest(key=key):
                self.rows[-1]["reopened"][key] = value
                self.persist()
                self.assertIn(key, self.native("check", self.summary, code=2))
                self.rows[-1]["reopened"] = copy.deepcopy(self.rows[-1]["live"])
        for record in ("reopened", "live"):
            self.rows[-1][record]["value_mm"] = 0
        self.persist(valid=False, change=None)
        self.assertEqual(json.loads(self.native("check", self.summary, code=3))["stop_reason"], "zero_relative_denominator")
        self.rows[-1]["nodes"] = self.rows[0]["nodes"]
        self.persist(valid=False, change=None)
        self.assertEqual(json.loads(self.native("check", self.summary, code=3))["stop_reason"], "mesh_not_refined")

    def test_seal_moves_and_detects_tampering(self):
        receipt = self.make_seal()
        expected = receipt["sha256"]
        self.assertEqual(expected, sha(self.seal))
        checks = self.verify(expected)["files"]
        self.assertEqual(len(checks), receipt["files"])
        self.assertTrue(all(item["ok"] for item in checks))
        moved = self.work / "moved"
        shutil.copytree(self.run, moved)
        self.assertTrue(self.verify(expected, root=moved)["ok"])
        # Change only the copy. The old absolute paths must never redirect verification to the source run.
        cwr = moved/"solve/level-2/work2-Static.CWR"
        cwr.write_bytes(b"CWR 1")
        (moved/"solve/level-1/PerformanceLog.txt").unlink()
        errors = self.verify(expected, root=moved, code=2)["files"]
        self.assertEqual({x["path"] for x in errors if not x["ok"]},
                         {"solve/level-2/work2-Static.CWR", "solve/level-1/PerformanceLog.txt"})
        foreign = read(self.approved)
        foreign["criterion"] = {"op": "target", "target": 123}
        mixed = self.work/"mixed-inputs.json"
        write(mixed, foreign)
        self.assertIn("Unsupported field", self.native("seal", self.summary, InputsFile=mixed,
                                                       OutputFile=self.work/"should-not-exist.json", code=2))
        submitted = read(self.seal)
        submitted["final_result"]["value_mm"] *= -1
        write(self.seal, submitted)
        self.assertFalse(self.verify(expected, code=2)["ok"])
        self.assertFalse(self.verify(sha(self.seal), code=2)["ok"])

    def test_cross_run_and_no_overwrite(self):
        receipt = self.make_seal()
        call = ["pwsh", "-NoProfile", "-File", CLI, "-Action", "seal", "-InputFile", self.summary,
                "-InputsFile", self.approved, "-OutputFile", self.seal]
        self.assertNotEqual(subprocess.run(call, capture_output=True).returncode, 0)
        self.assertEqual(receipt["sha256"], sha(self.seal))
        self.rows[-1]["model"] = str(self.work/"unrelated/solve/level-2/work2.sldprt")
        self.persist()
        self.assertIn("another run", self.native("seal", self.summary, InputsFile=self.approved,
                                                 OutputFile=self.work/"foreign.json", code=2))

    def test_grade_signed_units_freeze_and_build_mode(self):
        self.make_seal()
        baseline = read(self.seal)
        case = read(self.case)
        self.assertTrue(self.grade()["within_reference"])  # Equality at a zero target's absolute tolerance.
        for optimized in (False, True):
            for key in ("value_mm", "force_residual_percent"):
                submitted = copy.deepcopy(baseline)
                submitted["final_result"][key] *= -1 if key == "value_mm" else .01
                write(self.seal, submitted)
                self.assertFalse(self.grade(code=2, optimized=optimized)["ok"])
        write(self.seal, baseline)
        c = copy.deepcopy(case)
        c["criterion"]["absolute_tolerance"] = .99
        write(self.case, c)
        self.assertFalse(self.grade(code=3)["within_reference"])
        c["criterion"] = None
        write(self.case, c)
        self.assertEqual(self.grade()["compliance"], "not_requested")
        pinned = self.work/"criterion.json"
        write(pinned, dict(criterion=None))
        self.assertFalse(self.grade(code=2, extra=["--criterion", pinned, "--criterion-sha256", "0"*64])["ok"])

    def test_grader_uses_stricter_request_even_if_summary_claims_success(self):
        # Change is below 0.005 but above this request's 0.001.
        self.req["mesh_rel_tol"] = .001
        for key in ("live","reopened"):
            self.rows[0][key]["value_mm"] = -.99609375
        self.persist(valid=False, change=.00390625)
        self.make_seal()
        summary = read(self.summary)
        summary["valid"] = True
        write(self.summary, summary)
        submitted = read(self.seal)
        submitted["gates"]["valid"] = True
        submitted["files"]["solve/summary.json"] = dict(sha256=sha(self.summary), bytes=self.summary.stat().st_size)
        write(self.seal, submitted)
        for optimized in (False, True):
            result = self.grade(code=2, optimized=optimized)
            self.assertIn("Independent numerical gates", result["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
