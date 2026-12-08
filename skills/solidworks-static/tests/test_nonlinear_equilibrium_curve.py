import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from nonlinear_equilibrium_curve import analyze_path


class EquilibriumCurveTests(unittest.TestCase):
    def test_all_crossings_follow_the_accepted_branch_order(self):
        result = analyze_path([0, 1, 2, 3], [0, 5, 1, 7], [4, 8])
        self.assertEqual([row["kind"] for row in result["turning_points"]], ["maximum", "minimum"])
        first, second = result["target_loads"]
        self.assertEqual([row["sample_indices"] for row in first["crossings"]], [[0, 1], [1, 2], [2, 3]])
        for actual, expected in zip(first["crossings"], [0.8, 1.25, 2.5]):
            self.assertAlmostEqual(actual["displacement"], expected)
        self.assertEqual(second["crossings"], [])

    def test_constant_load_turning_interval_preserves_nonmonotone_displacement(self):
        result = analyze_path([0, 1, 2.2, 2.0, 3], [0, 3, 3, 3, 1], [3])
        [peak] = result["turning_points"]
        [crossing] = result["target_loads"][0]["crossings"]
        self.assertEqual(peak["kind"], "maximum")
        self.assertEqual(crossing["method"], "constant_load_interval")
        self.assertEqual(crossing["sample_indices"], [1, 3])
        self.assertEqual(crossing["displacement_interval"], [1, 2.2])
        self.assertIsNone(crossing["displacement"])

    def test_signed_sample_at_shared_segment_endpoint_is_counted_once(self):
        result = analyze_path([0, -1, -2], [0, -10, -20], [-10])
        self.assertEqual(result["turning_points"], [])
        [crossing] = result["target_loads"][0]["crossings"]
        self.assertEqual(crossing["method"], "sample")
        self.assertEqual(crossing["sample_indices"], [1, 1])
        self.assertEqual(crossing["displacement"], -1)

    def test_fixed_displacement_finds_all_folds_and_preserves_load_sign(self):
        result = analyze_path([0, -5, -3, -7], [0, 9, -2, 12], displacement_targets=[-4, -8])
        self.assertEqual([point["kind"] for point in result["displacement_turning_points"]], ["minimum", "maximum"])
        hit, missing = result["target_displacements"]
        self.assertEqual(hit["displacement"], -4)
        self.assertEqual([row["sample_indices"] for row in hit["crossings"]], [[0, 1], [1, 2], [2, 3]])
        for row, expected in zip(hit["crossings"], [7.2, 3.5, 1.5]):
            self.assertAlmostEqual(row["load"], expected)
        self.assertEqual(missing["crossings"], [])

    def test_displacement_plateau_keeps_the_signed_load_range(self):
        result = analyze_path([0, -2, -2, -2, -1], [0, 3, -6, -1, 5], displacement_targets=[-2])
        [turn] = result["displacement_turning_points"]
        [hit] = result["target_displacements"][0]["crossings"]
        self.assertEqual(turn["kind"], "minimum")
        self.assertEqual(hit["method"], "constant_displacement_interval")
        self.assertEqual(hit["sample_indices"], [1, 3])
        self.assertEqual(hit["load_interval"], [-6, 3])
        self.assertIsNone(hit["load"])

    def test_inverse_targets_do_not_change_legacy_results(self):
        x, y, p = [0., -1., -0.6, -2.], [0., 1., -1., 4.], [1.]
        before = analyze_path(x, y, p)
        self.assertNotIn("displacement_turning_points", before)
        after = analyze_path(x, y, p, displacement_targets=[])
        self.assertEqual({key: after[key] for key in before}, before)
        self.assertEqual(after["target_displacements"], [])
        with self.assertRaises(ValueError):
            analyze_path(x, y, p, displacement_targets=[float("inf")])

    def test_nonfinite_and_unpaired_inputs_fail(self):
        with self.assertRaises(ValueError):
            analyze_path([0, 1], [0, float("nan")])
        with self.assertRaises(ValueError):
            analyze_path([0], [0, 1])

    def test_clock_identifies_loading_and_return_with_nonuniform_increments(self):
        result = analyze_path([0, 2, 4, 3, 0], [0, 10, 14, 6, -1], [10],
                              displacement_targets=[2.0], sample_clocks=[0, .27, 1, 1.55, 2])
        loading, returning = result["target_displacements"][0]["crossings"]
        self.assertEqual((loading["clock"], loading["clock_interval"]), (.27, [.27, .27]))
        self.assertEqual(returning["clock_interval"], [1.55, 2])
        self.assertAlmostEqual(returning["clock"], 1.7)
        self.assertAlmostEqual(returning["load"], 11 / 3)
        [turn] = result["displacement_turning_points"]
        self.assertEqual((turn["clock"], turn["clock_interval"]), (1, [1, 1]))
        self.assertEqual(result["target_loads"][0]["crossings"][0]["clock"], .27)

    def test_clock_interval_preserves_displacement_dwell(self):
        result = analyze_path([0, -2, -2, -1], [0, 3, -6, -1],
                              displacement_targets=[-2], sample_clocks=[0, .6, .95, 1.2])
        [turn] = result["displacement_turning_points"]
        [hit] = result["target_displacements"][0]["crossings"]
        for row in (turn, hit):
            self.assertIsNone(row["clock"])
            self.assertEqual(row["clock_interval"], [.6, .95])

    def test_clock_rejects_missing_repeated_decreasing_or_nonfinite_values(self):
        for invalid in ([0.], [1., 1.], [2., 1.], [0., float("nan")]):
            with self.subTest(clock=invalid), self.assertRaisesRegex(ValueError, "clock"):
                analyze_path([0, 1], [0, 1], sample_clocks=invalid)

    def test_cli_pins_inputs_and_refuses_to_overwrite(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "curve.csv"
            output = Path(temporary) / "curve.json"
            source.write_text("w_mm,p_N\n0,0\n2,8\n", encoding="utf-8")
            digest = hashlib.sha256(source.read_bytes()).hexdigest()
            command = [sys.executable, "-B", str(SCRIPTS / "nonlinear_equilibrium_curve.py"), str(source), str(output),
                       "--displacement-column", "w_mm", "--load-column", "p_N", "--target-load", "4",
                       "--expected-curve-sha256"]
            wrong = subprocess.run(command + ["0" * 64], capture_output=True, check=False)
            self.assertEqual(wrong.returncode, 2)
            self.assertFalse(output.exists())
            subprocess.run(command + [digest], check=True)
            before = output.read_bytes()
            self.assertEqual(json.loads(before)["target_loads"][0]["crossings"][0]["displacement"], 1)
            repeated = subprocess.run(command + [digest], capture_output=True, check=False)
            self.assertEqual(repeated.returncode, 2)
            self.assertEqual(output.read_bytes(), before)

    def test_cli_reads_clock_column_and_keeps_legacy_output_optional(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "curve.csv"
            source.write_text("displacement,load,t\n0,0,0\n3,9,1\n0,0,2\n", encoding="utf-8")
            program = [sys.executable, "-B", str(SCRIPTS / "nonlinear_equilibrium_curve.py"), str(source)]
            clocked, legacy = directory / "clocked.json", directory / "legacy.json"
            subprocess.run(program + [str(clocked), "--target-displacement", "1.5", "--clock-column", "t"], check=True)
            subprocess.run(program + [str(legacy), "--target-displacement", "1.5"], check=True)
            report = json.loads(clocked.read_bytes())
            self.assertEqual(report["curve"]["clock_column"], "t")
            self.assertEqual([hit["clock"] for hit in report["target_displacements"][0]["crossings"]], [.5, 1.5])
            legacy_report = json.loads(legacy.read_bytes())
            self.assertNotIn("clock_column", legacy_report["curve"])
            self.assertNotIn("clock", legacy_report["target_displacements"][0]["crossings"][0])


if __name__ == "__main__":
    unittest.main()
