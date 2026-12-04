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


if __name__ == "__main__":
    unittest.main()
