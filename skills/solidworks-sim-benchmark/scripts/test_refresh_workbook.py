import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from point_reference import point_comparison
from refresh_workbook import VERDICTS, collect, historical_experiment, ledger_experiment, metric_result, refresh


def verified_case(root, task_id):
    seal = root / "case-result.json"
    seal.write_text(json.dumps(dict(task_id=task_id, status="sealed", input_manifest_sha256="a" * 64)), encoding="utf-8")
    verification = root / "verification.json"
    verification.write_text(json.dumps(dict(task_id=task_id, case_result=seal.name,
                            case_result_sha256=hashlib.sha256(seal.read_bytes()).hexdigest(),
                            inputs_verified=True, native_reopen_verified=True, physical_checks_passed=True)), encoding="utf-8")
    fingerprint = hashlib.sha256(verification.read_bytes()).hexdigest()
    case = dict(task_id=task_id, verification=verification.name, verification_sha256=fingerprint)
    comparison = dict(task_id=task_id, independent_verification=verification.name,
                      independent_verification_sha256=fingerprint)
    return case, comparison


class MetricVerdictTests(unittest.TestCase):
    def verdict(self, metric, overall):
        return metric_result("max_displacement_mm", metric, {}, "static", VERDICTS[overall])["verdict"]

    def test_mixed_case_uses_each_metrics_verdict(self):
        self.assertEqual(self.verdict({"within_tolerance": True}, "unmet"), VERDICTS["met"])
        self.assertEqual(self.verdict({"within_tolerance": False}, "unmet"), VERDICTS["unmet"])
        self.assertEqual(self.verdict({"within_published_relative_tolerance": True}, "met"), VERDICTS["met"])

    def test_indeterminate_case_retains_gate_and_explicit_metric_status(self):
        self.assertEqual(self.verdict({"within_tolerance": True}, "indeterminate"), VERDICTS["indeterminate"])
        self.assertEqual(self.verdict({"within_published_relative_tolerance": True}, "indeterminate"),
                         VERDICTS["indeterminate"])
        self.assertEqual(self.verdict({"numerical_status": "indeterminate", "within_tolerance": True}, "unmet"),
                         VERDICTS["indeterminate"])

    def test_explicit_scoring_base_is_distinct_from_reference_value(self):
        row = metric_result("outer_temperature_C", {
            "value": 232.0, "reference_value": 230.0, "unit": "C",
            "denominator_in_metric_units": 190.0,
            "published_tolerance": {"kind": "rel", "value": 0.05},
        }, {}, "开源复算", VERDICTS["met"])
        self.assertEqual(row["reference"], 230.0)
        self.assertEqual(row["errorDenominator"], 190.0)
        self.assertEqual(row["relativeTolerance"], 0.05)

    def test_verified_temperature_uses_absolute_scale_with_celsius_reporting(self):
        observation = {"value":293.15,"metric":{"unit":"K"}}
        reference = {"value":19,"metric":{"unit":"C"},"tolerance":{"absolute":0.1,"relative":0.01,"unit":"C"}}
        score = {"compliance":"met","observation":observation,"reference":reference,
                 "comparison":{"target":19,"value":20,"unit":"C","allowed_difference":2,
                               "relative_scale_in_reported_units":292.15}}
        row = metric_result("thermometer",score,{},"thermal",VERDICTS["met"])
        self.assertEqual((row["actual"],row["reference"],row["errorDenominator"]),(20,19,292.15))
        self.assertEqual((row["unit"], row["relativeTolerance"], row["absoluteTolerance"]), ("C", 0.01, 0.1))
        unpaired = metric_result("thermometer",dict(score,comparison=None,compliance="indeterminate"),
                                 {},"thermal",VERDICTS["indeterminate"])
        self.assertEqual((unpaired["actual"],unpaired["reference"],unpaired["unit"]),(293.15,None,"K"))
        self.assertTrue(unpaired["skipRelativeComparison"])

    def test_ordinary_refresh_rechecks_comparison_without_a_ledger_edit(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "catalog.jsonl").write_text('{"task_id":"part","status":"active"}\n', encoding="utf-8")
            comparison = root / "comparison.json"
            identity, bound = verified_case(root, "part")
            tip = dict(value=0.05, reference_value=0.05, unit="mm", relative_tolerance=0.05, numerical_status="met")
            record = json.dumps(dict(bound, numerical_status="met", reference_sha256="f" * 64,
                                     metrics={"tip": tip})).encode()
            case = dict(identity, stage="scored", score="met", comparison=comparison.name,
                        comparison_sha256=hashlib.sha256(record).hexdigest())
            ledger = root / "batch.json"
            ledger.write_text(json.dumps({"batch_id": "batch", "source_root": ".", "cases": [case]}), encoding="utf-8")
            original = ledger.read_bytes()
            config = root / "tracker.json"
            config.write_text(json.dumps({"workbook": "results.xlsx", "catalog": "catalog.jsonl", "source_root": ".",
                                          "dataset": "fixture", "batch_ledgers": [ledger.name]}), encoding="utf-8")

            def fake_build(_config, model, output, _previews):
                output.write_text(json.dumps(model["results"]), encoding="utf-8")

            with patch("refresh_workbook.build", side_effect=fake_build) as build:
                refresh(config)
                unavailable = build.call_args.args[1]["results"][0]
                self.assertEqual(unavailable["verdict"], VERDICTS["indeterminate"])
                comparison.write_bytes(record)
                self.assertEqual(refresh(config)["status"], "updated")
                restored = build.call_args.args[1]["results"][0]
                self.assertEqual((restored["actual"], restored["reference"], restored["verdict"]),
                                 (0.05, 0.05, VERDICTS["met"]))
                self.assertIsNone(refresh(config))
                comparison.write_bytes(b"{}")
                self.assertEqual(refresh(config)["status"], "updated")
                self.assertEqual(build.call_args.args[1]["results"][0], unavailable)
                self.assertEqual(ledger.read_bytes(), original)

    def test_explicit_catalog_and_ledger_have_independent_layouts(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            catalog = root/"register"/"parts.jsonl"
            ledger = root/"runs"/"checkpoint.json"
            source_root = root/"cad"
            contents = {catalog: b'{"task_id":"part","status":"active"}\n',
                        ledger: json.dumps({"batch_id":"batch","source_root":"../cad",
                                            "cases":[{"task_id":"part","stage":"prepared"}]}).encode()}
            model = collect(dict(dataset="source",source_root=source_root),catalog,contents,[],[ledger])
            self.assertEqual(model["overview"][0]["attempts"],1)
            self.assertEqual(model["overview"][0]["batch"],"batch")

    def test_historical_comparison_loads_named_metrics_and_pins_the_receipt(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            catalog, comparison = root/"catalog.jsonl", root/"comparison.json"
            comparison.touch()
            scope = dict(model=dict(sha256="a" * 64, configuration="default", representation="solid"),
                         load_case=dict(analysis_type="steady", result_step=1, material="metal",
                                        restraints=[], loads=["heat input"], connections=[]),
                         metric=dict(quantity="heat_flux", component="normal", aggregation="average", sampling="nodal",
                                     frame="model_global", region="outlet", surface="outer", value_mode="signed", unit="W/m²"))
            flux_row = point_comparison(dict(scope, value=95, numerically_valid=True), dict(scope, value=100,
                source="published outlet flux", tolerance=dict(relative=0.1, absolute=2, unit="W/m²", source="publication")))
            report = {"schema_version": 1, "task_id": "housing", "numerical_status": "unmet", "reference_sha256": "a" * 64,
                      "metrics": {"outlet_flux": flux_row,
                "twist": {"study_id": "load B", "numerical_status": "unmet",
                          "value": 0.2, "reference_value": 0.1, "unit": "rad", "absolute_tolerance": 0.01},
            }}
            contents = {catalog: b'{"task_id":"housing","status":"active"}\n',
                        comparison: json.dumps(report).encode()}
            source = {"kind":"comparison","task_id":"housing","sha256":hashlib.sha256(contents[comparison]).hexdigest()}
            config = {"dataset":"portable","source_root":root}
            history = [(source, comparison)]
            model = collect(config, catalog, contents, history, [])
            flux, twist = [next(row for row in model["results"] if row["metric"] == name)
                           for name in ("outlet_flux", "twist")]
            self.assertEqual((flux["actual"], flux["unit"], flux["verdict"]), (95, "W/m²", VERDICTS["met"]))
            self.assertEqual((flux["relativeTolerance"], flux["absoluteTolerance"]), (0.1, 2))
            self.assertEqual((twist["study"], twist["verdict"]), ("load B", VERDICTS["unmet"]))
            contents[comparison] += b" "
            with self.assertRaisesRegex(ValueError, "Historical record fingerprint differs"):
                collect(config, catalog, contents, history, [])

    def test_workbook_downgrades_a_pinned_but_incomplete_legacy_score(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            case, bound = verified_case(root, "sample")
            comparison = root / "comparison.json"
            for metrics in ({}, {"tip": dict(value=0.05, reference_value=0.05, unit="mm", numerical_status="met")}):
                with self.subTest(metrics=metrics):
                    comparison.write_text(json.dumps(dict(bound, numerical_status="met", metrics=metrics)), encoding="utf-8")
                    pinned = dict(case, stage="scored", score="met", comparison=comparison.name,
                                  comparison_sha256=hashlib.sha256(comparison.read_bytes()).hexdigest())
                    run = ledger_experiment({"batch_id": "sample"}, root / "batch.json", pinned)
                    self.assertEqual(run["verdict"], VERDICTS["indeterminate"])
                    self.assertTrue(all(row["verdict"] == VERDICTS["indeterminate"] for row in run["results"]))
                    if metrics:
                        self.assertEqual(run["results"][0]["actual"], 0.05)

    def test_historical_comparison_rechecks_its_declared_verification(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            _, bound = verified_case(root, "sample")
            archived = root / "archive" / "comparison.json"
            archived.parent.mkdir()
            record = dict(bound, independent_verification="../verification.json", schema_version=1, numerical_status="met",
                          reference_sha256="f" * 64, metrics={"tip": dict(value=1, reference_value=1, unit="mm",
                          absolute_tolerance=0.01, numerical_status="met")})
            contents = json.dumps(record).encode()
            archived.write_bytes(contents)
            source = dict(kind="comparison", task_id="sample", sha256=hashlib.sha256(contents).hexdigest())
            self.assertEqual(historical_experiment(source, contents, archived, root=root)["verdict"], VERDICTS["met"])
            (root / "case-result.json").write_text("{}", encoding="utf-8")
            result = historical_experiment(source, contents, archived, root=root)
            self.assertEqual(result["verdict"], VERDICTS["indeterminate"])
            self.assertEqual(result["results"][0]["actual"], 1)

    def test_identical_catalogs_with_different_approved_cad_require_release_root(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            ledger = root/"runs"/"batch.json"
            raw = b'{"task_id":"part","status":"active","inputs":[{"path":"part.step","role":"cad"}]}\n'
            catalogs = []
            cad_digests = []
            for release, geometry in (("v1", b"fixture STEP geometry 10x10x10"),
                                      ("v2", b"fixture STEP geometry 20x10x10")):
                catalog = root/release/"candidate"/"tasks.jsonl"
                catalog.parent.mkdir(parents=True)
                catalog.write_bytes(raw)
                cad = catalog.parent/"part.step"
                cad.write_bytes(geometry)
                cad_digests.append(hashlib.sha256(cad.read_bytes()).hexdigest())
                catalogs.append(catalog)
            self.assertNotEqual(*cad_digests)
            self.assertEqual(catalogs[0].read_bytes(), catalogs[1].read_bytes())

            content = {"dataset": "shared", "batch_id": "release-one",
                       "cases": [{"task_id": "part", "stage": "prepared"}]}
            digest = hashlib.sha256(raw).hexdigest()
            missing = ("missing_release_root",) * 2
            for binding, expected_attempts, reasons in (
                ({}, (0, 0), missing),
                ({"source_catalog_sha256": digest}, (0, 0), missing),
                ({"source_root": "../v1"}, (1, 0), (None, None)),
                ({"source_root": "../v1", "source_catalog_sha256": digest.upper()}, (1, 0), (None, None)),
                ({"source_root": "../v2", "source_catalog_sha256": digest}, (0, 1), (None, None)),
                ({"source_root": "../v1", "source_catalog_sha256": "f"*64}, (0, 0), ("catalog_digest_mismatch", None)),
            ):
                with self.subTest(binding=binding):
                    for catalog, attempts, reason in zip(catalogs, expected_attempts, reasons):
                        sources = {catalog: catalog.read_bytes(), ledger: json.dumps(content | binding).encode()}
                        result = collect({"dataset": "shared"}, catalog, sources, [], [ledger])
                        self.assertEqual(result["overview"][0]["attempts"], attempts)
                        self.assertEqual(result["unbound_ledgers"], [
                            {"path": ledger.as_posix(), "reason": reason}] if reason else [])

            old = json.dumps(content).encode()
            bound = {"source_root": root/"v1", "catalog_sha256": digest,
                     "ledger_sha256": hashlib.sha256(old).hexdigest()}
            config = {"dataset": "shared", "legacy_release_bindings": {ledger:bound}}
            for catalog, data, attempts in ((catalogs[0], old, 1), (catalogs[1], old, 0), (catalogs[0], old+b" ", 0)):
                with self.subTest(legacy_catalog=catalog, legacy_attempts=attempts):
                    result = collect(config,catalog,{catalog:raw,ledger:data},[],[ledger])
                    self.assertEqual(result["overview"][0]["attempts"],attempts)
                    self.assertEqual(result["unbound_ledgers"], [] if attempts else [
                        {"path":ledger.as_posix(),"reason":"legacy_release_binding_mismatch"}])


class PublicationMetricTests(unittest.TestCase):
    def test_descriptive_csv_rows_carry_the_recorded_pairing_issue(self):
        metric = {"unit": "Hz", "value": 42, "published_value": 41,
                  "source_csv": {"path": "measurements.csv"}, "difference_kind": "descriptive",
                  "pairing_issues": ["发布表缺少振型标识。"]}
        row = metric_result("frequency", metric, {}, "modal", VERDICTS["indeterminate"])
        self.assertEqual(row["note"], "发布表缺少振型标识。")
        self.assertEqual(row["verdict"], VERDICTS["indeterminate"])

    def test_raster_reference_interval_containing_zero_has_no_relative_ratio(self):
        metric = {
            "value": -0.0266, "reference_value": -0.0546, "unit": "°F",
            "reference_reading_interval": [-0.34, 0.23],
            "difference_value_minus_reference": 0.028, "pairable": True,
        }
        row = metric_result("temperature", metric, {}, "Study 1", VERDICTS["indeterminate"])
        self.assertTrue(row["skipRelativeComparison"])
        self.assertEqual((row["actual"], row["reference"]), (-0.0266, -0.0546))
        self.assertIn("[-0.34, 0.23] °F", row["note"])
        self.assertIn("0.028 °F", row["note"])
        self.assertEqual(row["verdict"], VERDICTS["indeterminate"])
        separated = metric | {"reference_reading_interval": [-0.34, -0.24]}
        explicit = metric | {"denominator_in_metric_units": 1.0}
        for valid in (separated, explicit):
            row = metric_result("temperature", valid, {}, "Study 1", VERDICTS["indeterminate"])
            self.assertFalse(row["skipRelativeComparison"])

    def test_untimed_publication_can_keep_a_timed_observation(self):
        result = metric_result("temperature", {
            "value": 3.7634, "reference_value": 3.76, "unit": "°C", "published_time_s": None,
            "evaluated_time_s": 2.0, "reference_column": "NAFEMS",
            "time_basis": "发布表的取值时刻未指定。", "signed_difference": 0.0034,
        }, {}, "Transient", VERDICTS["indeterminate"])
        self.assertTrue(result["skipRelativeComparison"])
        self.assertIn("发布列 NAFEMS", result["note"])
        self.assertIn("复算时刻 2 s", result["note"])
        self.assertIn("0.0034 °C", result["note"])

    def test_timed_diagnostic_rows_retain_values_and_skip_strict_comparison(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            comparison = directory / "comparison.json"
            metric = {"name": "Point temperature", "unit": "°C", "actual_time_s": 60,
                      "pairable": False, "pairing": "Publication time is unspecified.",
                      "conditional_difference_actual_minus_published_C": 0.2,
                      "published_column": "Simulation", "status": "indeterminate"}
            comparison.write_text(json.dumps({"metrics": [
                metric | {"actual_value": 94.65, "published_value": 94.45},
                metric | {"actual_value": 94.69, "published_value": 94.69, "published_column": "NAFEMS"},
            ]}), encoding="utf-8")
            verification = directory / "verification.json"
            verification.write_text(json.dumps({"metrics": [{"study_id": "Transient"}]}), encoding="utf-8")
            case = {"task_id": "sample", "stage": "consolidated", "score": "indeterminate",
                    "verification": verification.name,
                    "verification_sha256": hashlib.sha256(verification.read_bytes()).hexdigest(),
                    "comparison": comparison.name,
                    "comparison_sha256": hashlib.sha256(comparison.read_bytes()).hexdigest()}
            results = ledger_experiment({"batch_id": "sample-batch"}, directory / "batch.json", case)["results"]
            self.assertEqual(len(results), 2)
            self.assertEqual([(r["actual"], r["reference"]) for r in results], [(94.65, 94.45), (94.69, 94.69)])
            self.assertTrue(all(r["metric"] == "Point temperature" and r["study"] == "Transient" for r in results))
            self.assertTrue(all(r["skipRelativeComparison"] and r["verdict"] == VERDICTS["indeterminate"]
                                for r in results))
            self.assertIn("发布列 Simulation", results[0]["note"])
            self.assertIn("复算时刻 60 s", results[0]["note"])
            self.assertIn("Publication time is unspecified.", results[0]["note"])


class SupplementalReleaseTests(unittest.TestCase):
    def test_release_check_has_own_verdict_and_preserves_numerical_verdict(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            receipt = directory / "portability.json"
            receipt.write_text(json.dumps({"task_id": "sample", "case_result_sha256": "a" * 64, "passed": True}),
                               encoding="utf-8")
            release = {"path": receipt.name, "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
                       "verified_utc": "2026-01-01T00:02:00+00:00"}
            case = {"task_id": "sample", "case_result_sha256": "a" * 64, "stage": "consolidated", "score": "indeterminate",
                    "consolidated_utc": "2026-01-01T00:00:00+00:00", "supplemental_release": release}
            run = ledger_experiment({"batch_id": "sample-batch"}, directory / "batch.json", case)
            self.assertEqual(run["verdict"], VERDICTS["indeterminate"])
            result = run["results"][-1]
            self.assertEqual(result["verdict"], VERDICTS["met"])
            self.assertEqual(result["source"], receipt.as_uri())
            self.assertGreater(result["time"], run["time"])

            receipt.write_text("{}", encoding="utf-8")
            run = ledger_experiment({"batch_id": "sample-batch"}, directory / "batch.json", case)
            self.assertEqual(run["results"][-1]["verdict"], VERDICTS["indeterminate"])


class SupplementalReviewTests(unittest.TestCase):
    def test_open_source_metric_does_not_close_a_blocked_native_case(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            comparison = directory / "comparison.json"
            comparison.write_text(json.dumps({"task_id": "sample", "open_source_numerical_status": "met",
                                              "open_source_value": 332.97, "reference_value": 333.0,
                                              "published_tolerance": {"kind": "rel", "value": 0.01},
                                              "unit": "K", "reference_unit": "K",
                                              "pairing_issues": ["Published reference was rounded before release."],
                                              "reference_source": "Published temperature and tolerance"}), encoding="utf-8")
            case = {"task_id": "sample", "stage": "consolidated", "blocked_reason": "Authorization denied",
                    "frozen_checks": {"outputs": [{"key": "temperature_K"}]},
                    "supplemental_review": {"comparison": comparison.name,
                                            "comparison_sha256": hashlib.sha256(comparison.read_bytes()).hexdigest()}}
            run = ledger_experiment({"batch_id": "sample-batch"}, directory / "batch.json", case)
            self.assertEqual(run["status"], "受阻")
            self.assertEqual(run["verdict"], "")
            result = run["results"][-1]
            self.assertEqual(result["study"], "开源复算")
            self.assertEqual(result["actual"], 332.97)
            self.assertEqual(result["reference"], 333.0)
            self.assertEqual(result["verdict"], VERDICTS["met"])
            self.assertEqual(result["source"], comparison.as_uri())


class NativeMeshEvidenceTests(unittest.TestCase):
    def test_independent_frequencies_use_their_own_mesh_evidence(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            verification = directory/"verification.json"
            verification.write_text(json.dumps({"native_result_scope":"mesh only","method":"CalculiX 2.23",
                "native_reopen_verified":True,
                "studies":[{"id":"saved","fine_mesh_relative_change":.1}],
                "metrics":[{"study_id":"saved","key":key,"unit":"Hz","value":value,
                            "fine_mesh_relative_change":change,"levels":[{"size_mm":3.0}]}
                           for key,value,change in [("f1",10,.005),("f2",20,.007)]]}),encoding="utf-8")
            case = {"task_id":"sample","stage":"verified","verification":verification.name,
                    "verification_sha256":hashlib.sha256(verification.read_bytes()).hexdigest()}
            rows = ledger_experiment({"batch_id":"sample-batch"},directory/"batch.json",case)["results"]
            self.assertEqual([row["actual"] for row in rows],[10,20])
            self.assertEqual([row["meshChange"] for row in rows],[.005,.007])
            self.assertTrue(all("已重开核对" in row["note"] and "CalculiX 2.23" in row["note"] for row in rows))
            pending = {"task_id":"sample","stage":"prepared",
                       "frozen_conditions":{"native_result_scope":"mesh only","solver_method":"CalculiX 2.23"}}
            row = ledger_experiment({"batch_id":"sample-batch"},directory/"batch.json",pending)["results"][0]
            self.assertIn("计划重开",row["note"])

    def test_nonfrequency_mesh_evidence_reports_actual_solver_scope(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder).resolve()
            verification = directory / "verification.json"
            for scope in ("mesh only", "native mesh only"):
                with self.subTest(scope=scope):
                    verification.write_text(json.dumps({
                        "native_result_scope": scope, "method": "独立梁屈曲特征值。",
                        "native_reopen_verified": True,
                        "metrics": [{"study_id": "buckling", "key": "critical_load", "unit": "lbf",
                                     "value": 123, "levels": [{"value": 123}]}],
                    }), encoding="utf-8")
                    case = {"task_id": "sample", "stage": "verified", "verification": verification.name,
                            "verification_sha256": hashlib.sha256(verification.read_bytes()).hexdigest()}
                    report = ledger_experiment({"batch_id": "sample-batch"}, directory / "batch.json", case)
                    row = report["results"][0]
                    self.assertEqual(row["actual"], 123)
                    self.assertEqual(row["note"], "原生 CWR 网格已重开核对。独立梁屈曲特征值。")


if __name__ == "__main__":
    unittest.main()
