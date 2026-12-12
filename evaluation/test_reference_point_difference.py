"""Regression for descriptive force and moment deviations and strict scoring."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .reference_comparison import point_comparison, point_difference
else:
    from reference_comparison import point_comparison, point_difference


class ReferencePointDifference(unittest.TestCase):
    def test_moment_conversion_retains_sign(self):
        result = point_difference("moment", -0.1129848290276167, "N·m", 1.0, "lbf·in")
        self.assertEqual(result, dict(value=-1.0, reference_value=1.0, unit="lbf·in",
                                      delta=-2.0, absolute_delta=2.0, relative_error_ratio=2.0))

    def test_zero_reference_keeps_absolute_difference(self):
        result = point_difference("force", -4.4482216152605, "N", 0, "lbf")
        self.assertEqual(result["delta"], -1.0)
        self.assertEqual(result["absolute_delta"], 1.0)
        self.assertIsNone(result["relative_error_ratio"])

    def test_temperature_values_and_tolerance_intervals_use_distinct_conversions(self):
        absolute = point_difference("temperature", 20.0, "C", 68.0, "°F")
        self.assertEqual(absolute["delta"], 0.)
        warmed = point_difference("temperature_difference", 10.0, "K", 18.0, "°F")
        self.assertEqual(warmed["delta"], 0.)
        self.assertAlmostEqual(point_difference("temperature", 294.15, "K", 20, "C")["relative_error_ratio"],
                               1/293.15)
        with self.assertRaisesRegex(ValueError,"zero kelvin"):
            point_difference("temperature",-274,"C",1,"K")

    def test_dimension_mismatch_and_nonfinite_rejected(self):
        with self.assertRaisesRegex(ValueError, "units"):
            point_difference("moment", 1, "lbf", 1, "lbf·in")
        with self.assertRaisesRegex(ValueError, "finite"):
            point_difference("moment", float("nan"), "N·m", 1, "lbf·in")

    def test_descriptive_difference_is_separate_from_scoring(self):
        scope = {
            "model": dict(sha256="a" * 64, configuration="Base", representation="beam"),
            "load_case": dict(analysis_type="linear_static", result_step=1, material="isotropic",
                              restraints=["anchored end"], loads=["end force"], connections=[]),
            "metric": dict(quantity="moment", component="Z", aggregation="joint_couple",
                           sampling="nodal", frame="model_global", region="anchor",
                           surface="not_applicable", value_mode="signed"),
        }
        observation = dict(scope, metric=dict(scope["metric"], unit="N·m"),
                           value=-0.1129848290276167, numerically_valid=True)
        reference = dict(scope, metric=dict(scope["metric"], unit="lbf·in"), value=-1.0,
                         source="Independent beam reference")
        descriptive = point_difference("moment", observation["value"], "N·m", reference["value"], "lbf·in")
        self.assertEqual(descriptive["delta"], 0.0)
        score = point_comparison(observation, reference)
        self.assertEqual(score["compliance"], "indeterminate")
        self.assertIsNone(score["comparison"])
        self.assertEqual([issue["reason"] for issue in score["issues"]], ["missing_tolerance"])

        reference["tolerance"] = dict(unit="lbf·in", absolute=0, relative=0, source="Explicit regression tolerance")
        score = point_comparison(observation, reference)
        self.assertEqual(score["compliance"], "met")
        self.assertEqual(score["comparison"]["delta"], 0.0)

        reference["metric"]["value_mode"] = "magnitude"
        self.assertEqual(point_comparison(observation, reference)["compliance"], "indeterminate")

    def test_transient_comparison_needs_explicit_matching_seconds(self):
        common = {
            "model": dict(sha256="a"*64, configuration="Default", representation="solid"),
            "load_case": dict(analysis_type="transient_thermal", result_step=2,
                              material="isotropic", restraints=[], loads=["temperature"], connections=[]),
            "metric": dict(quantity="temperature", component="T", aggregation="point", sampling="nodal",
                           frame="model_global", region="sensor", surface="not_applicable", value_mode="signed", unit="C"),
            "value": 36.,
        }
        actual = dict(common, numerically_valid=True)
        reference = dict(common, source="Independent temperature history",
                         tolerance=dict(absolute=0.,relative=0.,unit="C",source="Point tolerance"))
        self.assertEqual(point_comparison(actual, reference)["compliance"], "indeterminate")
        actual["load_case"] = dict(common["load_case"], time_s=.02, time_origin="heating_start")
        reference["load_case"] = dict(common["load_case"], time_s=.2, time_origin="heating_start")
        self.assertEqual(point_comparison(actual, reference)["issues"][0]["field"], "load_case.time_s")
        reference["load_case"]["time_s"] = .02
        self.assertEqual(point_comparison(actual, reference)["compliance"], "met")

    def test_time_domain_cli_checks_origins_and_aligns_actual_seconds(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = root/"attempt"
            attempt.mkdir()

            def write(name, record):
                path = root/name
                raw = json.dumps(record).encode()
                path.write_bytes(raw)
                return str(path), hashlib.sha256(raw).hexdigest()

            task, manifest = "transient-part", "a"*64
            seal, seal_hash = write("attempt/result.json", dict(task_id=task, status="sealed",
                                                               input_manifest_sha256=manifest))
            scope = dict(model=dict(sha256="b"*64, configuration="Base", representation="solid"),
                         metric=dict(quantity="displacement", component="X", aggregation="point", sampling="nodal",
                                     frame="model_global", region="probe", surface="external", value_mode="signed",
                                     unit="mm"), value=1)
            case = dict(result_step=2, material="elastic", restraints=[], loads=["impact"], connections=[])
            drop = dict(analysis_type="DropTest", time_s=.020)
            solver_clock = dict(drop, time_origin="solver_start")
            contact_clock = dict(drop, time_origin="first_geometric_contact")
            alignment = dict(origin="first_geometric_contact", origin_time_s=.005,
                             source="Geometric contact measured on the archived solver clock")
            aligned = dict(solver_clock, time_s=.025, time_alignment=alignment)
            timed_modal = dict(analysis_type="ModalTimeHistory", time_s=.020, time_origin="load_onset")
            frequency = dict(analysis_type="LinearDynamic", analysis_subtype="HarmonicResponse",
                             frequency_Hz=10., response_convention="complex")
            cases = (
                ("camel-no-time", {"analysis_type": "ModalTimeHistory"}, {"analysis_type": "ModalTimeHistory"},
                 "load_case.time_s"),
                ("snake-no-time", {"analysis_type": "modal_time_history"}, {"analysis_type": "modal_time_history"},
                 "load_case.time_s"),
                ("drop-no-origin", drop, drop, "load_case.time_origin"),
                ("drop-unknown-origin", dict(drop, time_origin="unknown"), dict(drop, time_origin="unknown"),
                 "load_case.time_origin"),
                ("different-origins", solver_clock, contact_clock, "load_case.time_origin"),
                ("time-history-aliases-different-steps", timed_modal,
                 dict(timed_modal, analysis_type="modal_time_history", result_step=7), None),
                ("verified-offset", aligned, contact_clock, None),
                ("wrong-time-after-offset", dict(aligned, time_s=.020), contact_clock, "load_case.time_s"),
                ("offset-without-source", dict(aligned, time_alignment=dict(alignment, source="")), contact_clock,
                 "load_case.time_alignment"),
                ("inconsistent-event-time", aligned, dict(aligned, time_alignment=dict(alignment, origin_time_s=.006)),
                 "load_case.time_alignment"),
                ("frequency-without-clock", frequency, frequency, None),
                ("frequency-requires-same-step", frequency, dict(frequency, result_step=3), "load_case.result_step"),
            )
            for name, actual, expected, issue in cases:
                with self.subTest(name=name):
                    verification, verified_sha = write("verification.json", dict(
                        schema_version=1, task_id=task, case_result=seal, case_result_sha256=seal_hash,
                        input_manifest_sha256=manifest, inputs_verified=True, native_reopen_verified=True,
                        physical_checks_passed=True,
                        observations={"probe": dict(scope, load_case=case | actual, numerically_valid=True)}))
                    reference, reference_sha = write("reference.json", dict(schema_version=1, task_id=task, metrics={
                        "probe": dict(scope, load_case=case | expected, source="Independent reference",
                                      tolerance=dict(absolute=0, relative=0, unit="mm", source="Point tolerance"))}))
                    output = root/f"{name}.json"
                    run = subprocess.run([sys.executable, "-X", "utf8", "-B", str(Path(__file__).with_name("grade.py")),
                                          "compare-metrics", "--verification", verification, "--verification-sha256", verified_sha,
                                          "--reference", reference, "--reference-sha256", reference_sha, "--output", str(output)],
                                         capture_output=True, encoding="utf-8")
                    self.assertEqual(run.returncode, 4 if issue else 0, run.stderr)
                    report = json.loads(output.read_text(encoding="utf-8"))["metrics"]["probe"]
                    self.assertEqual(report["compliance"], "indeterminate" if issue else "met")
                    if issue:
                        self.assertIn(issue, {item["field"] for item in report["issues"]})
                    if name == "verified-offset":
                        self.assertEqual(report["time_pairing"]["origin"], "first_geometric_contact")
                        self.assertAlmostEqual(report["time_pairing"]["observation_time_s"], .020)

    def test_score_named_frequency_and_temperature_with_independent_receipt(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = root/"attempt"
            attempt.mkdir()

            def write(path, record):
                path.write_text(json.dumps(record), encoding="utf-8")
                return hashlib.sha256(path.read_bytes()).hexdigest()

            task, manifest = "part-29", "a"*64
            seal = attempt/"result.json"
            sealed = write(seal,dict(task_id=task,status="sealed",input_manifest_sha256=manifest))
            model = dict(sha256="b"*64,configuration="Revision",representation="solid")
            cases = dict(analysis_type="linear_modal",result_step=1,material="verified material",
                         restraints=["support"],loads=[],connections=[])
            metric = dict(quantity="frequency",component="1",aggregation="mode",
                          sampling="eigensystem",frame="model_global",region="model",
                          surface="not_applicable",value_mode="signed")
            freq = dict(model=model,load_case=cases,metric=dict(metric,unit="kHz"), value=.125,numerically_valid=True)
            temperature = dict(model=model, load_case=dict(cases,analysis_type="steady_thermal"),
                               metric=dict(metric,quantity="temperature",component="scalar",aggregation="point",
                                           sampling="nodal",unit="C"),value=21,numerically_valid=True)
            verification, reference, output = (root/f"{name}.json" for name in ("verification","reference","comparison"))
            proof = dict(schema_version=1,task_id=task,input_manifest_sha256=manifest,
                         case_result=str(seal),case_result_sha256=sealed,
                         inputs_verified=True,native_reopen_verified=True,physical_checks_passed=True,
                         observations={"mode_1":freq,"sensor":temperature})
            source = dict(schema_version=1,task_id=task,metrics={
                "mode_1":dict(freq,metric=dict(freq["metric"],unit="Hz"),value=125,source="spectral reference",
                              tolerance=dict(unit="Hz",absolute=0,relative=0,source="spectral regression")),
                "sensor":dict(temperature,metric=dict(temperature["metric"],unit="F"),value=68,source="thermometer",
                              tolerance=dict(unit="F",absolute=1.8,relative=0,source="sensor regression"))})
            reference_sha = write(reference,source)

            def run(verified_sha, destination=output):
                return subprocess.run([sys.executable,"-X","utf8","-B",str(Path(__file__).with_name("grade.py")),"compare-metrics",
                                       "--verification",str(verification),"--verification-sha256",verified_sha,
                                       "--reference",str(reference),"--reference-sha256",reference_sha,
                                       "--output",str(destination)],capture_output=True,encoding="utf-8")

            verified_sha = write(verification,proof)
            scored = run(verified_sha)
            self.assertEqual(scored.returncode,0,scored.stderr)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["numerical_status"],"met")
            self.assertEqual(report["metrics"]["sensor"]["comparison"]["delta"],1.8)
            self.assertEqual(run(verified_sha).returncode,2)
            proof["physical_checks_passed"] = False
            failed_sha = write(verification,proof)
            self.assertEqual(run(verified_sha,root/"forged.json").returncode,2)
            physical_failure = root/"insufficient.json"
            self.assertEqual(run(failed_sha,physical_failure).returncode,4)
            self.assertEqual(json.loads(physical_failure.read_text(encoding="utf-8"))["numerical_status"],"indeterminate")


if __name__ == "__main__":
    unittest.main()
