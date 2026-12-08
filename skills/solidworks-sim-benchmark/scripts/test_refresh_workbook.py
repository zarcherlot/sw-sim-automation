import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from refresh_workbook import VERDICTS, ledger_experiment, metric_result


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


class PublicationMetricTests(unittest.TestCase):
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
            case = {"task_id": "sample", "case_result_sha256": "a" * 64, "stage": "consolidated", "score": "unmet",
                    "consolidated_utc": "2026-01-01T00:00:00+00:00", "supplemental_release": release}
            run = ledger_experiment({"batch_id": "sample-batch"}, directory / "batch.json", case)
            self.assertEqual(run["verdict"], VERDICTS["unmet"])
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
                                              "relative_tolerance": 0.01, "unit": "K"}), encoding="utf-8")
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
