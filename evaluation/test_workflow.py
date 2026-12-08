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

if __package__:
    from .reference_comparison import point_comparison
else:
    from reference_comparison import point_comparison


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

    def test_saved_study_verification_binds_request_model_and_cwr(self):
        run = self.work / "saved-study"
        run.mkdir()
        request = self.work / "saved-request.json"
        write(request, dict(model=str(self.model), model_sha256=sha(self.model), study="Load A"))
        shutil.copyfile(request, run / "request.json")
        measured = dict(nodes=17, elements=4, ures_max_mm=dict(node=9, value=0.5, xyz_m=[0, 1, 0]),
                        von_nodal_max_MPa=dict(node=8, value=1.5, xyz_m=[0, 0, 1]))
        for name in ("live.json", "reopened.json"):
            write(run / name, measured)
        write(run / "definition.json", dict(study="Load A", configuration="Default"))
        write(run / "mesh.json", dict(code=0, nodes=17, elements=4))
        write(run / "solver.json", dict(code=0))
        (run / "work.sldprt").write_bytes(b"solved copy")
        cwr = run / "work.cwr"
        cwr.write_bytes(b"result ABC")
        write(run / "rerun.json", dict(study="Load A", configuration="Default", source_sha256=sha(self.model),
                                      model="work.sldprt", cwr="work.cwr", reopen_matched=True, reopened=measured))
        manifest = run / "rerun-manifest.json"
        def inventory():
            entries = [dict(path=p.relative_to(run).as_posix(), length=p.stat().st_size, sha256=sha(p))
                       for p in run.rglob("*") if p != manifest and p.is_file()]
            write(manifest, dict(schema="saved-static-study/1", files=entries))
        inventory()
        def verify(code=0):
            return json.loads(self.native("verify", manifest, code=code, RunDirectory=run,
                                          InputsFile=request, ExpectedSha256=sha(manifest)))
        legacy = verify()
        self.assertTrue(legacy["ok"])
        self.assertEqual(legacy["solver_listing"]["status"], "not_recorded")
        original_request = read(request)
        write(request, dict(original_request, displacement_component="UY"))
        shutil.copyfile(request, run / "request.json")
        write(run / "rerun.json", dict(read(run / "rerun.json"), step=1))
        inventory()
        self.assertIn("Missing requested signed displacement evidence", verify(2)["error"])
        component = dict(schema="saved-static-displacement-component/1", component="UY",
                         coordinate_frame="model_global", region="all_mesh_nodes", unit="mm", step=1,
                         cwr=cwr.name, cwr_sha256=sha(cwr),
                         minimum=dict(node=9, value=-.4, xyz_m=[0, 1, 0]),
                         maximum=dict(node=8, value=.25, xyz_m=[0, 0, 1]))
        live_component = run / "displacement-component-live.json"
        reopened_component = run / "displacement-component-reopened.json"
        write(live_component, component)
        write(reopened_component, component)
        inventory()
        self.assertTrue(verify()["ok"])
        write(reopened_component, dict(component, cwr_sha256="f" * 64))
        inventory()
        self.assertIn("different result database", verify(2)["error"])
        altered = copy.deepcopy(component)
        altered["minimum"]["value"] = -.2
        write(reopened_component, altered)
        inventory()
        self.assertIn("Signed displacement extrema differ", verify(2)["error"])
        write(reopened_component, dict(component, component="UX"))
        inventory()
        self.assertIn("displacement definition differs", verify(2)["error"])
        write(request, original_request)
        shutil.copyfile(request, run / "request.json")
        live_component.unlink()
        reopened_component.unlink()
        inventory()
        write(run / "definition.json", dict(study="Load B", configuration="Default"))
        inventory()
        self.assertIn("definition", verify(2)["error"])
        write(run / "definition.json", dict(study="Load A", configuration="Default"))
        inventory()
        # Re-pin a self-inconsistent evidence bundle to test semantic checks independently of byte hashes.
        live = dict(measured, support_reactions=[dict(name="Left", force_N=[0, 2, 0], detail=None)])
        reopened = copy.deepcopy(live)
        reopened["support_reactions"][0]["force_N"][1] = 1
        summary = read(run / "rerun.json")
        summary.update(support_reopen_matched=True, reopened=reopened)
        write(run / "live.json", live)
        write(run / "reopened.json", reopened)
        write(run / "rerun.json", summary)
        inventory()
        self.assertIn("support_reopen_matched", verify(2)["error"])
        summary["support_reopen_matched"] = False
        write(run / "rerun.json", summary)
        inventory()
        self.assertIs(verify()["support_reopen_matched"], False)
        live["support_reactions"][0].update(force_N=None, detail="unavailable")
        summary["support_reopen_matched"] = None
        write(run / "live.json", live)
        write(run / "rerun.json", summary)
        inventory()
        self.assertIsNone(verify()["support_reopen_matched"])
        live["support_reactions"] = copy.deepcopy(reopened["support_reactions"])
        summary["support_reopen_matched"] = True
        write(run / "live.json", live)
        write(run / "rerun.json", summary)
        inventory()
        self.assertIs(verify()["support_reopen_matched"], True)
        (run / "solver-logs").mkdir()
        listing = run / "solver-logs/work.OUT"
        listing_text = ("International System of Units, SI, is used for all input/output data.\n"
                        "(NUMNP) = 17\n(NUME) = 4\n(NLCASE) = 1\n(FISOL) = 5\n"
                        "MAXIMUM RESULTANT DISPLACEMENT\nNODE 9\nMAX. 5.00000E-04\n"
                        "MAXIMUM NODAL VON MISES STRESS & ERROR ESTIMATE FOR LOAD CASE 1\n"
                        "********\nNODE 8\nMAX. 0.15000E+07\n")
        listing.write_text(listing_text, encoding="ascii")
        inventory()
        checked = verify()["solver_listing"]
        self.assertEqual((checked["status"], checked["flags"]["FISOL"]), ("matched", 5))
        base_request = read(request)
        write(request, dict(base_request, equation_solver="intel_direct_sparse"))
        shutil.copyfile(request, run / "request.json")
        inventory()
        self.assertTrue(verify()["ok"])
        listing.write_text(listing_text.replace("(FISOL) = 5", "(FISOL) = 2"), encoding="ascii")
        inventory()
        self.assertIn("FISOL", verify(2)["error"])
        write(request, base_request)
        shutil.copyfile(request, run / "request.json")
        listing.write_text(listing_text.replace("NODE 9", "NODE 10"), encoding="ascii")
        inventory()
        self.assertEqual(verify()["solver_listing"]["status"], "values_agree_nodes_differ")
        listing.write_text(listing_text.replace("5.00000E-04", "5.00000E-01"), encoding="ascii")
        inventory()
        self.assertIn("URES", verify(2)["error"])
        listing.write_text(listing_text.replace("(NLCASE) = 1", "(NLCASE) = 2"), encoding="ascii")
        inventory()
        self.assertEqual(verify()["solver_listing"]["status"], "unsupported_listing")
        cwr.write_bytes(b"result XYZ")
        self.assertIn("work.cwr", verify(2)["error"])
        cwr.write_bytes(b"result ABC")
        write(request, dict(model=str(self.model), study="Another study"))
        self.assertIn("request differs", verify(2)["error"])
        shutil.copyfile(run / "request.json", request)
        self.model.write_bytes(b"another model")
        self.assertIn("model differs", verify(2)["error"])


    def test_saved_remote_listing_requires_pinned_scope_and_wrench(self):
        run = self.work / "saved-remote"
        run.mkdir()
        request = self.work / "remote-request.json"
        write(request, dict(model=str(self.model), study="Direct", equation_solver="ffeplus"))
        shutil.copyfile(request, run / "request.json")
        model = run / "work.sldprt"
        cwr = run / "work.cwr"
        model.write_bytes(b"native model stand-in")
        cwr.write_bytes(b"native CWR stand-in")
        measured = dict(nodes=17, elements=4, ures_max_mm=dict(node=9, value=.5, xyz_m=[0, 1, 0]),
                        von_nodal_max_MPa=dict(node=8, value=1.5, xyz_m=[0, 0, 1]),
                        support_reactions=[dict(name="Fixed", force_N=[-100, .2, 0], detail=None)])
        for name in ("live.json", "reopened.json"):
            write(run / name, measured)
        selection = [dict(kind="face")]
        fixture = dict(name="Fixed", type_code=2, state_raw=0, selected=selection,
                       parameters=dict(restraint_type="swsRestraintTypeFixed"))
        remote = dict(name="Distributed", type_code=11, state_raw=0, selected=selection)
        write(run / "definition.json", dict(study="Direct", configuration="Default", boundaries=[fixture, remote],
                                             large_displacement=False, soft_springs=False, inertial_relief=False,
                                             thermal_results=0, flow_pressure=0, contact_sets=0, component_contacts=0))
        write(run / "mesh.json", dict(code=0, nodes=17, elements=4))
        write(run / "solver.json", dict(code=0))
        write(run / "rerun.json", dict(study="Direct", configuration="Default", source_sha256=sha(self.model),
                                      model=model.name, cwr=cwr.name, reopen_matched=True,
                                      support_reopen_matched=True, reopened=measured))
        manifest = run / "rerun-manifest.json"
        (run / "solver-logs").mkdir()
        listing = run / "solver-logs/work.OUT"
        text = ("International System of Units, SI\n(NLCASE) = 1\n(MODEX) = 0\n(FISOL) = 2\n"
                "(NUMNP) = 18\n(NUME) = 5\n"
                "MAXIMUM RESULTANT DISPLACEMENT\nNODE 9\nMAX. 5.00000E-04\n"
                "MAXIMUM NODAL VON MISES STRESS & ERROR ESTIMATE FOR LOAD CASE 1\nNODE 8\nMAX. 1.50000E+06\n")
        listing.write_text(text, encoding="ascii")

        def rebuild_manifest():
            write(manifest, dict(schema="saved-static-study/1", files=[
                dict(path=path.relative_to(run).as_posix(), length=path.stat().st_size, sha256=sha(path))
                for path in run.rglob("*") if path.is_file() and path != manifest]))

        rebuild_manifest()
        audit = self.work / "independent-audit.json"
        proof = self.work / "remote-evidence.json"
        point = [1, 2, 3]
        force, moment = [100, 0, 0], [0, 0, 10]
        report = dict(model_sha256=sha(model), cwr_sha256=sha(cwr), nodes=17, elements=4, step=1,
                      fixture_nodes=5, load_nodes=7, max_displacement_mm=.5, peak_node=9, max_fixed_displacement_mm=0,
                      definition=dict(support_name="Fixed", remote_load_name="Distributed", load_type=0, scope_readback=True,
                                      distributed_supported=True, point_mm=point, applied_force_N=force, applied_moment_N_m=moment),
                      reaction_N=[-100, .2, 0], reaction_moment_at_remote_point_N_m=[0, 0, -10],
                      force_balance_residual_N=.2, moment_balance_residual_N_m=0,
                      relative_wrench_residual=.002, force_moment_checks_passed=True)

        def save_corroboration():
            write(audit, report)
            write(proof, dict(schema="static-remote-load-evidence/1", audit=dict(path=str(audit), sha256=sha(audit)),
                              application_point_mm=point, force_N=force, moment_N_m=moment,
                              balance_length_m=.2, balance_relative_tolerance=.005))

        def verify(code=0, *, with_proof=True, digest=None):
            extra = {"RemoteLoadEvidenceFile":proof, "RemoteLoadEvidenceSha256":digest or sha(proof)} if with_proof else {}
            return json.loads(self.native("verify", manifest, code=code, RunDirectory=run, InputsFile=request,
                                          ExpectedSha256=sha(manifest), **extra))

        save_corroboration()
        self.assertIn("mesh counts", verify(2, with_proof=False)["error"])
        self.assertIn("SHA-256 mismatch", verify(2, digest="0"*64)["error"])
        passed = verify()
        self.assertEqual(passed["solver_listing"]["mesh_count_basis"], "single_remote_load_solver_system")
        self.assertEqual((passed["solver_listing"]["extra_nodes"], passed["solver_listing"]["extra_elements"]), (1, 1))
        self.assertEqual(passed["remote_load_evidence"]["relative_wrench_residual"], .002)

        # Near-cancelling archived forces can shift a few piconewtons when JSON is reparsed.
        original = copy.deepcopy(report)
        force[0] = 50000
        report["reaction_N"] = [-49999.9995, 0, 0]
        report["force_balance_residual_N"] = .00050000001
        report["relative_wrench_residual"] = .00050000001 / force[0]
        save_corroboration()
        self.assertTrue(verify()["ok"])
        force[0] = 100
        report = original
        save_corroboration()

        listing.write_text(text.replace("(NUME) = 5", "(NUME) = 6"), encoding="ascii")
        rebuild_manifest()
        self.assertIn("mesh counts", verify(2)["error"])
        listing.write_text(text.replace("(NUMNP) = 18", "(NUMNP) = 17").replace("(NUME) = 5","(NUME) = 4"), encoding="ascii")
        rebuild_manifest()
        self.assertEqual(verify(with_proof=False)["solver_listing"]["mesh_count_basis"], "finite_element_mesh")
        listing.write_text(text, encoding="ascii")
        rebuild_manifest()

        report["reaction_moment_at_remote_point_N_m"] = [0, 0, -9]
        report["moment_balance_residual_N_m"] = 1
        report["relative_wrench_residual"] = .05
        save_corroboration()
        self.assertIn("exceeds", verify(2)["error"])
        report["cwr_sha256"] = "0"*64
        save_corroboration()
        self.assertIn("sealed model and CWR", verify(2)["error"])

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

    def test_versioned_grade_accepts_negative_x_and_generic_limits(self):
        self.make_seal()
        case = read(self.case)
        case.pop("criterion")
        case["expected"]["region_ref"] = "free_end"
        case["case_id"] = "self_weight"
        write(self.case,case)
        pinned = self.work/"criterion.json"
        versioned = dict(kind="criterion",schema_version=1,id="free_x",case_id="self_weight",
                         metric=dict(quantity="displacement",component="X",value_mode="negative_magnitude",
                                     aggregation="min",region_ref="free_end",sampling="nodal",frame="model_global",unit="mm"),
                         decision_basis="point",limit={"op":"lower","lower":1.0},limit_source="frozen allowance",
                         required_checks=["G2.reopened_value_matches","G3.direction_and_location_plausible"])
        write(pinned,versioned)
        result=self.grade(extra=["--criterion",pinned,"--criterion-sha256",sha(pinned)])
        self.assertEqual((result["compliance"],result["nominal_margin_mm"]),("met",0.))
        versioned["decision_basis"]="band"
        write(pinned,versioned)
        result=self.grade(code=4,extra=["--criterion",pinned,"--criterion-sha256",sha(pinned)])
        self.assertEqual((result["compliance"],result["validity"]),("indeterminate","insufficient"))
        versioned["metric"]["component"]="Y"
        write(pinned,versioned)
        self.assertIn("scope mismatch",self.grade(code=2,extra=["--criterion",pinned,"--criterion-sha256",sha(pinned)])["error"])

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

    def independent_reference(self):
        case = read(self.case)
        case.pop("criterion")
        write(self.case, case)
        return {
            "schema_version": 1,
            "model": {"sha256": sha(self.model).upper(), "configuration": "Default", "representation": "solid"},
            "load_case": {
                "analysis_type": "linear_static", "result_step": 1, "connections": [],
                "material": {"young_pa": 1e9, "poisson": .25, "density_kg_m3": 1},
                "restraints": [{"kind": "fixed_face", "axis": "Z", "side": "min", "coordinate_m": 0}],
                "loads": [{"kind": "gravity", "frame": "model_global", "vector_m_s2": [-8, 0, 0]}],
            },
            "metric": {
                "quantity": "displacement", "unit": "m", "component": "X", "aggregation": "min",
                "sampling": "nodal", "frame": "model_global", "surface": "not_applicable",
                "value_mode": "negative_magnitude",
                "region": {"kind": "planar_face", "axis": "Z", "side": "max", "coordinate_m": 1},
            },
            "value": .001125, "source": "Independent synthetic bend reference",
            "tolerance": {"unit": "m", "absolute": .000125, "relative": 0, "source": "Registered tolerance"},
        }

    def score_reference(self, reference, code=0):
        path = self.work / "reference.json"
        write(path, reference)
        return self.grade(code=code, extra=["--reference", path, "--reference-sha256", sha(path)])

    def test_reference_comparison_gates_scope_units_and_tolerance(self):
        reference = self.independent_reference()
        self.make_seal()
        verified = self.score_reference(reference)
        self.assertTrue(verified["evidence_verified"])
        self.assertEqual(verified["comparison"]["value"], .001)
        self.assertEqual(verified["comparison"]["margin"], 0)
        self.assertEqual(verified["compliance"], "met")
        tighter = copy.deepcopy(reference)
        tighter["tolerance"]["absolute"] = .000124
        self.assertEqual(self.score_reference(tighter, code=3)["compliance"], "unmet")

        unknown = copy.deepcopy(reference)
        unknown["load_case"]["result_step"] = 21
        unknown["load_case"]["loads"][0]["vector_m_s2"] = [-4, 0, 0]
        unknown["model"]["sha256"] = "a"*64
        unknown["metric"]["component"] = "Y"
        unknown["metric"]["value_mode"] = "signed"
        unknown["metric"]["region"] = {"kind": "whole_model"}
        unknown["metric"].pop("unit")
        unknown.pop("tolerance")
        decision = self.score_reference(unknown, code=4)
        self.assertEqual(decision["compliance"], "indeterminate")
        self.assertIsNone(decision["comparison"])
        self.assertEqual({issue["field"] for issue in decision["issues"]}, {
            "load_case.result_step", "load_case.loads[0].vector_m_s2[0]", "model.sha256", "metric.component",
            "metric.value_mode", "metric.region.kind", "metric.region.axis", "metric.region.side",
            "metric.region.coordinate_m", "metric.unit", "reference.tolerance",
        })

    def test_point_reference_accepts_psi_and_lbf_with_sourced_tolerance(self):
        reference_template = self.independent_reference()
        for quantity, unit, si_unit, si_value in (
            ("stress", "psi", "MPa", 6.894757293168361),
            ("force", "lbf", "N", 4448.2216152605),
        ):
            with self.subTest(quantity=quantity, unit=unit):
                reference = copy.deepcopy(reference_template)
                reference["metric"].update(quantity=quantity, unit=unit)
                reference["value"] = 1000.0
                reference["tolerance"].update(unit=unit, absolute=1e-8, relative=0)
                observed = dict(reference, numerically_valid=True, value=si_value,
                                metric=dict(reference["metric"], unit=si_unit))
                result = point_comparison(observed, reference)
                self.assertEqual(result["compliance"], "met")
                self.assertAlmostEqual(result["comparison"]["value"], 1000.0)

                reference.pop("tolerance")
                result = point_comparison(observed, reference)
                self.assertEqual(result["compliance"], "indeterminate")
                self.assertEqual([issue["reason"] for issue in result["issues"]], ["missing_tolerance"])

    def test_reference_is_only_read_after_verification(self):
        reference = self.independent_reference()
        self.make_seal()
        path = self.work / "reference.json"
        write(path, reference)
        frozen_hash = sha(path)
        write(path, dict(reference, value=10))
        self.assertIn("SHA-256 mismatch", self.grade(code=2, extra=[
            "--reference", path, "--reference-sha256", frozen_hash])["error"])
        path.unlink()
        self.assertIn("reference.json", self.grade(code=2, extra=[
            "--reference", path, "--reference-sha256", frozen_hash])["error"])
        part = Path(self.rows[-1]["cwr"])
        part.write_bytes(b"changed CWR")
        blocked = self.grade(code=2, extra=["--reference", path, "--reference-sha256", frozen_hash])
        self.assertIn(part.name, blocked["error"])
        self.assertNotIn("reference.json", blocked["error"])
        self.assertEqual(blocked["compliance"], "indeterminate")

    def test_reference_needs_numerically_valid_measurement(self):
        reference = self.independent_reference()
        self.req["mesh_rel_tol"] = .01
        self.persist(valid=False)
        self.make_seal()
        decision = self.score_reference(reference, code=4)
        self.assertTrue(decision["evidence_verified"])
        self.assertFalse(decision["numerically_valid"])
        self.assertEqual([issue["reason"] for issue in decision["issues"]], ["numerical_evidence_insufficient"])


    def write_saved_manifest(self):
        files = [dict(path=file.relative_to(self.run).as_posix(), length=file.stat().st_size, sha256=sha(file))
                 for file in sorted(self.run.rglob("*")) if file.is_file()]
        write(self.seal, dict(schema="saved-static-study/1", files=files))

    def test_saved_shell_scenario_verifies_signed_pressure_and_native_definitions(self):
        self.run = self.work / "shell scenario"
        self.run.mkdir()
        source_study = "Load A"
        study = source_study + " - Scenario"
        configuration = "Default"
        scenario = dict(thickness_mm=2.4, pressure_psi=30)
        request = self.run / "request.json"
        write(request, dict(model=str(self.model), study=source_study, configuration=configuration,
                            shell_stress_components=[], scenario=scenario))
        source_pressure = dict(unit="swsStrengthUnitPSI", value=-10, reverse_direction=True)
        rebuilt_pressure = dict(source_pressure, value=-30)
        def definition(name, pressure):
            return dict(study=name, configuration=configuration,
                        boundaries=[dict(type_code=1, state=0, parameters=pressure)])

        readback = dict(scenario, pressure_psi_signed=-30, pressure_reverse_direction=True)
        records = {
            "definition-original.json": definition(source_study, source_pressure),
            "definition.json": definition(study, rebuilt_pressure),
            "definition-reopened.json": definition(study, rebuilt_pressure),
            "scenario-source-pressure.json": dict(parameters=source_pressure),
            **{name: readback for name in ("scenario.json", "scenario-saved.json", "scenario-reopened.json")},
        }
        for name, record in records.items():
            write(self.run / name, record)
        result = dict(nodes=3, elements=1, ures_max_mm=dict(node=1, value=.5, xyz_m=[0, 0, 0]),
                      von_nodal_max_MPa=dict(node=1, value=1, xyz_m=[0, 0, 0]))
        for name in ("live.json", "reopened.json"):
            write(self.run / name, result)
        write(self.run / "mesh.json", dict(code=0, nodes=3, elements=1))
        write(self.run / "solver.json", dict(code=0))
        model, cwr = self.run / "shell.sldprt", self.run / "shell.CWR"
        model.write_bytes(b"synthetic shell part")
        cwr.write_bytes(b"synthetic shell results")
        write(self.run / "rerun.json", dict(study=study, source_study=source_study, configuration=configuration,
                                          source_sha256=sha(self.model), model=model.name, cwr=cwr.name,
                                          reopen_matched=True, reopened=result))
        tables = {}
        for stage in ("live-fields", "reopened-fields"):
            folder = self.run / stage
            folder.mkdir()
            for name in ("nodes.csv", "elements.csv", "translations.csv", "reactions.csv",
                         "stress-top-VON.csv", "stress-bottom-VON.csv"):
                path = folder / name
                path.write_text(f"synthetic {name}\n", encoding="utf-8")
                tables[name] = sha(path)
        write(self.run / "shell-fields.json", dict(schema="saved-shell-field-tables/1", step=1, study=study,
                                                   configuration=configuration, model_sha256=sha(model),
                                                   cwr_sha256=sha(cwr), live=tables, reopened=tables))

        def verify(code=0):
            self.write_saved_manifest()
            return json.loads(self.native("verify", self.seal, code=code, RunDirectory=self.run,
                                          InputsFile=request, ExpectedSha256=sha(self.seal)))

        self.assertTrue(verify()["ok"])
        conflicts = {
            "scenario-reopened.json": dict(readback, pressure_psi_signed=-10),
            "definition.json": definition(study, dict(rebuilt_pressure, reverse_direction=False)),
            "definition-reopened.json": definition(study, dict(rebuilt_pressure, value=-10)),
            "definition-original.json": definition(source_study, dict(source_pressure, value=10)),
        }
        for name, conflict in conflicts.items():
            with self.subTest(file=name):
                write(self.run / name, conflict)
                try:
                    self.assertIn(name, verify(2)["error"])
                finally:
                    write(self.run / name, records[name])
        original = definition(source_study, None)
        original["boundaries"][0]["detail_error"] = "Close saved pressure readback returned 3"
        write(self.run / "definition-original.json", original)
        write(self.run / "scenario-source-pressure.json", dict(parameters=source_pressure, close_code=3))
        self.assertTrue(verify()["ok"])
        write(self.run / "scenario-source-pressure.json", dict(parameters=source_pressure, close_code=0))
        self.assertIn("definition-original.json", verify(2)["error"])

    def saved_submission(self):
        self.run = self.run / "saved study"
        self.run.mkdir()
        identity = dict(configuration="Profile", study="组合载荷")
        request = self.work / "saved-request.json"
        write(request, dict(model=str(self.model), model_sha256=sha(self.model), mesh_scale=.8, **identity))
        shutil.copyfile(request, self.run / "request.json")
        inputs = self.inputs | {"request": dict(path=str(request), sha256=sha(request))}
        write(self.case, dict(schema_version=1, inputs=inputs, expected=dict(metric="ures_max_mm")))
        peak = dict(node=11, value=.375, xyz_m=[0, .2, .1])
        measured = dict(nodes=27, elements=8, ures_max_mm=peak,
                        von_nodal_max_MPa=dict(node=9, value=3.25, xyz_m=[0, .1, .2]))
        for name in ("live.json", "reopened.json"):
            write(self.run / name, measured)
        write(self.run / "mesh.json", dict(code=0, nodes=27, elements=8, scale=.8, failed=False))
        write(self.run / "solver.json", dict(code=0))
        (self.run / "work.sldprt").write_bytes(b"synthetic working part")
        (self.run / "work.CWR").write_bytes(b"synthetic solved results")
        write(self.run / "rerun.json", dict(**identity, source_sha256=sha(self.model), model="work.sldprt",
                                           cwr="work.CWR", step=1, component_frame="model_global", reopen_matched=True,
                                           reopened=measured, mesh_convergence="not_assessed_by_single_run"))
        model_type = "swsMaterialModelTypeLinearElasticIsotropic"
        material = dict(body="Body", model_type=model_type, young_pa=2e9, poisson=.25, density_kg_m3=1100)
        native_material = dict(body="Body", model_type=model_type,
                               properties_SI={key: dict(value=value, temperature_curve=False) for key, value in
                                              (("EX", 2e9), ("NUXY", .25), ("DENS", 1100))})
        options = dict(soft_springs=False, inertial_relief=False, thermal_results=0, flow_pressure=0)
        load_face = dict(kind="face", feature="Loaded wall", surface="plane", area_m2=.02,
                         box_m=[0, 0, .2, .1, .2, .2], normal=[0, 0, 1])
        support_face = dict(kind="face", feature="Base", surface="cylinder", area_m2=.01,
                            box_m=[0, 0, 0, .1, .1, .02])
        force = dict(force_type="swsForceTypeNormal", unit="swsForceUnitNOrNm", normal_force_or_torque=240,
                     components_enabled=[False]*3, components=[0]*3, moments_enabled=[False]*3, moments=[0]*3,
                     nonuniform=False)
        spring = dict(unit="swsUnitSI", stiffness_type="swsStiffnessTypeTotal",
                      normal_stiffness=18000, shear_stiffness=24000)
        direction = [0, 0, -1]
        write(self.run / "definition.json", dict(
            **identity, **options, large_displacement=False, contact_sets=0, component_contacts=0,
            materials=[native_material], boundaries=[
                dict(name="Loading", state_raw=0, direction_raw=direction, reference=None,
                     selected=[dict(load_face, persist_ref=[11, 24])], parameters=dict(kind="force", **force)),
                dict(name="Support", state_raw=0, direction_raw=None, reference=None,
                     selected=[dict(support_face, normal=None, persist_ref=[12, 24])],
                     parameters=dict(kind="elastic_support", **spring)),
            ],
        ))
        self.write_saved_manifest()
        return dict(
            schema_version=1,
            model=dict(sha256=sha(self.model), representation="solid", **identity),
            load_case=dict(
                analysis_type="linear_static", result_step=1, material=[material], connections=[], options=options,
                loads=[dict(kind="force", state_raw=0, direction_raw=direction, selected=[load_face], parameters=force)],
                restraints=[dict(kind="elastic_support", state_raw=0, selected=[support_face], parameters=spring)],
            ),
            metric=dict(quantity="displacement", component="URES", aggregation="max", sampling="nodal",
                        unit="m", frame="model_global", region=dict(kind="whole_model"),
                        surface="not_applicable", value_mode="magnitude"),
            value=.000375, source="Independent synthetic results",
            tolerance=dict(unit="m", absolute=.00005, relative=0, source="Approved software replay tolerance"),
        )

    def test_saved_shell_verifies_stress_digests_and_global_si_reaction_listing(self):
        self.saved_submission()
        request = self.work / "saved-request.json"
        write(request, dict(read(request), shell_stress_components=["SX"]))
        shutil.copyfile(request, self.run / "request.json")

        tables = ["nodes.csv", "elements.csv", "translations.csv", "reactions.csv",
                  "stress-top-SX.csv", "stress-bottom-SX.csv", "stress-top-VON.csv", "stress-bottom-VON.csv"]
        digests = {}
        for stage in ("live-fields", "reopened-fields"):
            folder = self.run / stage
            folder.mkdir()
            for name in tables:
                file = folder / name
                file.write_text("synthetic sealed field\n", encoding="ascii")
                digests[name] = sha(file)
        summary = read(self.run / "rerun.json")
        fields_path = self.run / "shell-fields.json"
        fields = dict(
            schema="saved-shell-field-tables/1", step=1, study=summary["study"],
            configuration=summary["configuration"], model_sha256=sha(self.run / summary["model"]),
            cwr_sha256=sha(self.run / summary["cwr"]), live=digests, reopened=digests,
        )
        write(fields_path, fields)

        listing = self.run / "solver-logs/work.OUT"
        listing.parent.mkdir()
        solver_header = ("International System of Units, SI, is used for all input/output data.\n"
                         "(NUMNP) = 27\n(NUME) = 8\n(NLCASE) = 1\n(ITHERM) = 1\n"
                         "MAXIMUM RESULTANT DISPLACEMENT\nNODE 11\nMAX. 3.75000E-04\n")
        reaction_table = ("R E A C T I O N   F O R C E   F O R   LOAD CASE NO.  1\n"
                          "********\n\nNODE CSYS    Fx Fy Fz Mx My Mz\n"
                          "FOR REQUESTED     (Global Cartesian Coord. System)\n"
                          "NODES    FX FY FZ MX MY MZ\n"
                          "Total React. 0.9259E-05 0.9766D-03 -.7889E-30 0 0 -.4768E-06\n")

        def verify(text):
            listing.write_text(text, encoding="ascii")
            self.write_saved_manifest()
            result = json.loads(self.native("verify", self.seal, RunDirectory=self.run,
                                            InputsFile=request, ExpectedSha256=sha(self.seal)))
            self.assertTrue(result["ok"])
            return result["solver_listing"]

        result = verify(solver_header + reaction_table)
        self.assertEqual(result["status"], "shell_displacement_matched")
        self.assertEqual(result["reaction_total"], dict(
            coordinate_frame="model_global", scope="requested_nodes", load_case=1,
            force_N=[9.259e-6, .0009766, -7.889e-31], nodal_couples_Nm=[0, 0, -4.768e-7],
        ))
        for unsupported_table in ("", reaction_table * 2,
                                  reaction_table.replace("Global Cartesian", "Local Cartesian"),
                                  reaction_table.replace("CASE NO.  1", "CASE NO.  2")):
            with self.subTest(table=unsupported_table):
                self.assertIsNone(verify(solver_header + unsupported_table)["reaction_total"])
        self.assertEqual(verify(solver_header.replace("International System of Units, SI", "English units")
                                + reaction_table)["status"], "unsupported_listing")

        write(fields_path, dict(fields, identical_signed_stress_components=["SX"]))
        self.assertEqual(verify(solver_header + reaction_table)["status"], "shell_displacement_matched")
        for incorrect in ([], ["SX", "VON"]):
            with self.subTest(identical_signed_stress_components=incorrect):
                write(fields_path, dict(fields, identical_signed_stress_components=incorrect))
                self.write_saved_manifest()
                rejection = self.native("verify", self.seal, RunDirectory=self.run, InputsFile=request,
                                        ExpectedSha256=sha(self.seal), code=2)
                self.assertIn("Identical signed shell stress components disagree", rejection)

        for stage in ("live-fields", "reopened-fields"):
            bottom = self.run / stage / "stress-bottom-SX.csv"
            bottom.write_text("id,stress_MPa\n1,-1\n", encoding="ascii")
        digests[bottom.name] = sha(bottom)
        write(fields_path, dict(fields, identical_signed_stress_components=[]))
        self.assertEqual(verify(solver_header + reaction_table)["status"], "shell_displacement_matched")

    def test_saved_study_verifies_explicit_unmeshed_curvature_size(self):
        self.saved_submission()
        request_path = self.work / "saved-request.json"
        request = dict(read(request_path), unmeshed_global_size_mm=25)
        write(request_path, request)
        shutil.copyfile(request_path, self.run / "request.json")

        def verify(code=0):
            self.write_saved_manifest()
            return json.loads(self.native("verify", self.seal, code=code, RunDirectory=self.run,
                                          InputsFile=request_path, ExpectedSha256=sha(self.seal)))

        self.assertIn("Missing unmeshed curvature mesh evidence", verify(2)["error"])
        mesh_path = self.run / "mesh.json"
        mesh = dict(read(mesh_path), size_m=.02, tolerance_m=.016, mesher=1, quality=1, controls=0)
        write(mesh_path, mesh)
        result = dict(mesh, curvature_max_m=.02, curvature_min_m=.016)
        receipt = dict(schema="saved-static-unmeshed-curvature/1", mesh_scale=.8, nominal_global_size_mm=25,
                       source_mesh_state=0, source_mesher=1, source_quality=1, source_controls=0,
                       native_recommended_maximum_m=.03, native_recommended_minimum_m=.02, result=result)
        receipt_path = self.run / "mesh-length-basis.json"
        write(receipt_path, receipt)
        self.assertTrue(verify()["ok"])
        write(receipt_path, dict(receipt, result=dict(result, curvature_min_m=.015)))
        self.assertIn("mesh bounds differ", verify(2)["error"])
        write(receipt_path, dict(receipt, mesh_scale=1))
        self.assertIn("approved nominal size or scale", verify(2)["error"])
        write(receipt_path, dict(receipt, source_mesh_state=1))
        self.assertIn("mesh state, mesher, quality, or build status differs", verify(2)["error"])

    def test_saved_study_grades_verified_displacement_and_stress(self):
        reference = self.saved_submission()
        result = self.score_reference(reference)
        self.assertEqual((result["native_replay"], result["compliance"]), ("passed", "met"))
        self.assertEqual(result["numerical_scope"], "native_replay")
        self.assertEqual(result["measurement"], dict(field="ures_max_mm", node=11, xyz_m=[0, .2, .1]))
        self.assertEqual(result["comparison"]["value"], reference["value"])
        self.assertEqual(result["evidence_refs"]["cwr"]["sha256"], sha(self.run / "work.CWR"))
        self.assertEqual(self.grade()["compliance"], "not_requested")
        unmet = self.score_reference(dict(reference, value=.0006), code=3)
        self.assertEqual((unmet["native_replay"], unmet["compliance"]), ("passed", "unmet"))

        case = read(self.case)
        case["expected"]["metric"] = "von_nodal_max_MPa"
        write(self.case, case)
        reference.update(
            metric=dict(reference["metric"], quantity="stress", component="VON", unit="Pa",
                        extraction="ICWResults.GetMinMaxStress"),
            value=3_250_000,
            tolerance=dict(reference["tolerance"], unit="Pa", absolute=100),
        )
        stress = self.score_reference(reference)
        self.assertEqual((stress["measurement"]["node"], stress["observation"]["metric"]["unit"]), (9, "MPa"))
        self.assertEqual(stress["comparison"]["value"], 3_250_000)

    def test_saved_study_reference_requires_complete_matching_scope_and_point(self):
        reference = self.saved_submission()
        mismatched = copy.deepcopy(reference)
        mismatched["load_case"]["restraints"][0]["parameters"]["normal_stiffness"] *= 2
        decision = self.score_reference(mismatched, code=4)
        self.assertEqual((decision["native_replay"], decision["comparison"]), ("passed", None))
        self.assertEqual([(i["field"], i["reason"]) for i in decision["issues"]], [
            ("load_case.restraints[0].parameters.normal_stiffness", "scope_mismatch"),
        ])

        # Even a numeric endpoint with a matching scope does not become a point result.
        decision = self.score_reference(dict(reference, value_kind="display_range"), code=4)
        self.assertIsNone(decision["comparison"])
        self.assertEqual([i["reason"] for i in decision["issues"]], ["not_point_reference"])

        definition_path = self.run / "definition.json"
        definition = read(definition_path)
        definition["boundaries"][0]["parameters"].pop("components")
        definition["boundaries"].append(dict(type_code=32, parameters=dict(kind="native_definition_not_expanded")))
        write(definition_path, definition)
        self.write_saved_manifest()
        decision = self.score_reference(reference, code=4)
        self.assertEqual((decision["native_replay"], decision["comparison"]), ("passed", None))
        self.assertEqual({(i["field"], i["reason"]) for i in decision["issues"]}, {
            ("load_case.loads[0].parameters.components", "missing_observation"),
            ("load_case.unexpanded_boundaries", "missing_reference"),
        })
        self.assertIsNone(decision["observation"]["load_case"]["loads"][0]["parameters"]["components"])

    def test_saved_study_checks_current_cwr_before_opening_reference(self):
        self.saved_submission()
        reference_path = self.work / "unavailable-reference.json"
        extra = ["--reference", reference_path, "--reference-sha256", "8"*64]
        cwr = self.run / "work.CWR"
        mesh = self.run / "mesh.json"
        write(mesh, dict(read(mesh), mesh_only_cwr_sha256=sha(cwr)))
        self.write_saved_manifest()
        stale = self.grade(code=2, extra=extra)
        self.assertIn("CWR did not change after meshing", stale["error"])
        self.assertNotIn(reference_path.name, stale["error"])
        cwr.write_bytes(b"post-seal modification")
        failed = self.grade(code=2, extra=extra)
        self.assertFalse(failed["ok"])
        self.assertIn(cwr.name, failed["error"])
        self.assertNotIn(reference_path.name, failed["error"])

    def test_saved_grade_binds_approved_inputs_and_case_type(self):
        reference = self.saved_submission()
        case = read(self.case)
        case["kind"] = "shell_bending"
        write(self.case, case)
        self.assertIn("shell bending seal", self.score_reference(reference, code=2)["error"])

        del case["kind"]
        case["inputs"]["model"]["sha256"] = "8" * 64
        write(self.case, case)
        self.assertIn("approved model digest", self.grade(code=2)["error"])

        case["inputs"]["model"]["sha256"] = sha(self.model)
        original = Path(case["inputs"]["request"]["path"])
        write(original, dict(read(original), mesh_scale=.5))
        case["inputs"]["request"]["sha256"] = sha(original)
        write(self.case, case)
        self.assertIn("Approved rerun request differs", self.grade(code=2)["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
