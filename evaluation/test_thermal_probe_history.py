import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/thermal_probe_history.py"
sys.path.insert(0, str(SCRIPT.parent))
from thermal_probe_history import summarize


class ThermalProbeHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "probes.txt"

    def test_exact_row_is_distinct_from_adjacent_published_time(self):
        self.path.write_text("time,inner,outer\n0,30,32\n1.001,50,40\n2,20,35\n", encoding="utf-8")
        args = [sys.executable, "-B", str(SCRIPT), str(self.path), "--skip-header", "--unit", "C",
                "--pair", "wall", "2", "3", "--sample-s", "1.000", "1.001", "9"]
        data = json.loads(subprocess.check_output(args))
        row = data["pairs"]["wall"]
        self.assertEqual((data["sample_count"], data["window_s"]), (3, [0, 2]))
        self.assertEqual((row["max_delta_K"], row["max_time_s"], row["min_delta_K"], row["min_time_s"]),
                         (10, 1.001, -15, 2))
        gap, exact, beyond = row["samples"]
        self.assertEqual((gap["method"], gap["bracket_s"], gap["outer_C"]), ("between_samples", [0, 1.001], None))
        self.assertEqual((exact["method"], exact["outer_C"]), ("exact", 40))
        self.assertEqual((beyond["method"], beyond["outer_C"]), ("outside_history", None))

    def test_kelvin_columns_and_explicit_interpolation(self):
        self.path.write_text("0 300 300 290\n2 330 320 335\n", encoding="utf-8")
        r = summarize(self.path, 1, [("a", 2, 3), ("b", 2, 4)], "K", [1], "whitespace", interpolate=True)
        self.assertEqual(r["pairs"]["a"]["max_delta_K"], 10.)
        self.assertEqual(r["pairs"]["b"]["min_delta_K"], -5.)
        sample, = r["pairs"]["a"]["samples"]
        self.assertEqual(sample["method"], "linear")
        self.assertAlmostEqual(sample["outer_C"], 36.85)
        self.assertAlmostEqual(r["pairs"]["b"]["outer_range_C"][0], 16.85)

    def test_invalid_histories_fail_before_aggregation(self):
        for text in ("0,3,2\n0,5,4\n", "1,4,7\n0,2,1\n", "0,NaN,3\n", "0,2\n", ""):
            with self.subTest(text=text):
                self.path.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError):
                    summarize(self.path, 1, [("wall", 2, 3)], "C", [0])


if __name__ == "__main__":
    unittest.main()
