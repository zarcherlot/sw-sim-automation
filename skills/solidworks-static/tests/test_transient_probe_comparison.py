import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from transient_probe_comparison import evaluate


class TransientProbeComparisonTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)
        trace = self.base / "trace.csv"
        t = np.linspace(0, 0.010, 101)
        elapsed = t - np.where(t < 0.005, 0.00224, 0.00751)
        value = np.where(t < 0.005, -6.006, -6.004) + 8e4 * elapsed**2
        np.savetxt(trace, np.c_[t, value, 16e4 * elapsed], delimiter=",", comments="", header="time,uy,vy")
        self.request = {
            "clock": "physical_seconds",
            "history": {"path": trace.name, "sha256": hashlib.sha256(trace.read_bytes()).hexdigest(),
                        "time_column": "time", "value_column": "uy", "rate_column": "vy",
                        "quantity": "global UY", "unit": "in"},
            "reporting_clock": {"start_s": 0.0, "end_s": 0.010, "step_s": 0.0005},
            "events": [
                {"key": "first", "kind": "minimum", "window_s": [0.0015, 0.003],
                 "reference": {"response": {"value": -6.0}, "time_s": {"value": 0.0024}}},
                {"key": "second", "kind": "minimum", "window_s": [0.007, 0.0085],
                 "reference": {"response": {"reference_reading_interval": [-6.02, -5.98]}}},
            ],
        }

    def test_near_equal_lobes_are_paired_by_time_despite_sample_ranking(self):
        result = evaluate(self.request, self.base)
        self.assertEqual(result["reporting_clock"]["samples"], 21)
        a, b = result["events"]
        self.assertLess(a["accepted"]["signed_value"], b["accepted"]["signed_value"])
        self.assertGreater(a["reported"]["signed_value"], b["reported"]["signed_value"])
        self.assertAlmostEqual(a["interpolated"]["time_s"], 0.00224, places=12)
        self.assertAlmostEqual(a["interpolated"]["signed_value"], -6.006, places=12)
        self.assertAlmostEqual(a["diagnostic_difference"]["value"]["from_displayed_point"], -0.006, places=12)
        self.assertAlmostEqual(b["interpolated"]["time_s"], 0.00751, places=12)
        np.testing.assert_allclose(b["diagnostic_difference"]["value"]["from_reading_interval"], [-0.024, 0.016])

    def test_an_explicit_time_preserves_sample_and_interpolation_provenance(self):
        self.request["events"] = [
            {"key": "stored", "kind": "at_time", "time_s": 0.0025},
            {"key": "off_grid", "kind": "at_time", "time_s": 0.00225},
        ]
        a, b = evaluate(self.request, self.base)["events"]
        self.assertEqual(a["accepted"], a["reported"])
        self.assertIsNone(a["interpolated"])
        self.assertIsNone(b["accepted"])
        self.assertIsNone(b["reported"])
        self.assertAlmostEqual(b["interpolated"]["signed_value"], -6.006 + 8e-6, places=12)
        del self.request["history"]["rate_column"]
        _, linear = evaluate(self.request, self.base)["events"]
        self.assertEqual(linear["interpolated"]["method"], "piecewise_linear")
        self.assertAlmostEqual(linear["interpolated"]["signed_value"], -6.005792, places=12)

    def test_sparse_accepted_steps_still_allow_hermite_extremum(self):
        path = self.base / "sparse.csv"
        path.write_text("time,uy,vy\n0,1,-4\n1,1,4\n", encoding="utf-8")
        spec = dict(self.request, history=dict(self.request["history"], path=path.name,
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest()),
                    events=[{"key": "minimum", "kind": "minimum", "window_s": [0, 1]}])
        spec.pop("reporting_clock")
        event = evaluate(spec, self.base)["events"][0]
        self.assertIsNone(event["accepted"])
        self.assertIsNone(event["reported"])
        self.assertEqual(event["interpolated"]["time_s"], .5)
        self.assertEqual(event["interpolated"]["signed_value"], 0.)

    def test_absent_sample_and_bad_fingerprint_are_rejected(self):
        self.request["reporting_clock"]["step_s"] = 0.00025
        with self.assertRaisesRegex(ValueError, "time absent"):
            evaluate(self.request, self.base)
        self.request["history"]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
            evaluate(self.request, self.base)

    def test_window_between_samples_uses_adjacent_steps_for_local_turns(self):
        trace = self.base / "trace.csv"
        trace.write_text("time,uy\n0,0\n1,5\n2,4\n3,2\n4,4\n5,8\n", encoding="utf-8")
        history = self.request["history"]
        del history["rate_column"]
        history["sha256"] = hashlib.sha256(trace.read_bytes()).hexdigest()
        self.request["reporting_clock"] = {"start_s": 0, "end_s": 4, "step_s": 2}
        self.request["events"] = [
            {"key": "aligned", "kind": "minimum", "window_s": [1, 4]},
            {"key": "between", "kind": "minimum", "window_s": [0.8, 4.2]},
            {"key": "maximum", "kind": "maximum", "window_s": [0.8, 4.2]},
        ]
        aligned, between, maximum = evaluate(self.request, self.base)["events"]
        self.assertEqual(aligned["accepted"], between["accepted"])
        self.assertEqual((between["accepted"]["time_s"], between["accepted"]["signed_value"]), (3, 2))
        self.assertEqual((maximum["accepted"]["time_s"], maximum["accepted"]["signed_value"]), (1, 5))
        self.assertIsNone(between["reported"])

    def test_monotone_window_and_duplicate_events_are_rejected(self):
        original = self.request["events"].copy()
        self.request["events"][0] = {**original[0], "window_s": [0.0, 0.001]}
        with self.assertRaisesRegex(ValueError, "interior signed extremum"):
            evaluate(self.request, self.base)
        self.request["events"] = [original[0], original[0]]
        with self.assertRaisesRegex(ValueError, "keys must be unique"):
            evaluate(self.request, self.base)


if __name__ == "__main__":
    unittest.main()

