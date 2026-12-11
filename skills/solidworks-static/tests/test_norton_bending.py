"""Check signed section stress, actual moment knots and clock scaling."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from norton_bending import calculate


def request(exponent=3.):
    return {
        "schema_version": 1, "width_m": 0.03, "depth_m": 0.026,
        "young_pa": 85e9, "creep_a_pa_n_s": 1.e-28,
        "time_power": 1, "stress_exponent": exponent,
        "moment_history_s_Nm": [[0., 2.], [3., 14.], [31., 14.], [34., -4.], [83., -4.]],
        "output_times_s": [0., 3., 20., 31., 34., 83.],
        "probe_offsets_m": [-0.013, -0.003, 0., 0.003, 0.013], "quadrature_orders": [24, 48],
    }


class NortonBendingTests(unittest.TestCase):
    def test_zero_creep_and_sign_reversal_match_elastic_solution(self):
        spec = request()
        spec["creep_a_pa_n_s"] = 0.
        result = calculate(spec)
        for sample, moment in zip(result["samples"], [2., 14., 14., 14., -4., -4.], strict=True):
            expected = moment * np.array(spec["probe_offsets_m"]) / (spec["width_m"] * spec["depth_m"]**3 / 12)
            np.testing.assert_allclose(sample["transient_stress_Pa"], expected, rtol=1.e-11)
            self.assertIsNone(sample["held_moment_steady_stress_Pa"])

    def test_linear_norton_keeps_linear_stress_and_matches_held_limit(self):
        spec = request(exponent=1.)
        spec["creep_a_pa_n_s"] = 1.2e-12
        result = calculate(spec)
        for sample in result["samples"]:
            np.testing.assert_allclose(sample["transient_stress_Pa"], sample["elastic_at_current_moment_Pa"], rtol=3e-11)
            np.testing.assert_allclose(sample["held_moment_steady_stress_Pa"], sample["elastic_at_current_moment_Pa"])

    def test_actual_clock_changes_non_linear_redistribution_and_preserves_equilibrium(self):
        spec = request()
        spec["creep_a_pa_n_s"] = 1.7e-25
        result = calculate(spec)
        while_held, later = result["samples"][2:4]
        self.assertEqual(later["moment_Nm"], while_held["moment_Nm"])
        self.assertLess(later["transient_stress_Pa"][-1], while_held["transient_stress_Pa"][-1])
        for sample in result["samples"]:
            values = np.array(sample["transient_stress_Pa"])
            np.testing.assert_allclose(values, -values[::-1], rtol=32 * np.finfo(values.dtype).eps, atol=0.)
        self.assertLess(result["quadrature"][-1]["maximum_moment_residual_Nm"], 1e-10)
        half = spec["depth_m"]/2.
        signed_m = later["moment_Nm"]
        steady_surface = (2. + 1./spec["stress_exponent"]) * signed_m / (2. * spec["width_m"] * half**2)
        self.assertAlmostEqual(later["held_moment_steady_stress_Pa"][-1], steady_surface, places=8)

        rescaled = {**spec,
                    "moment_history_s_Nm": [[5*t, m] for t, m in spec["moment_history_s_Nm"]],
                    "output_times_s": [5*t for t in spec["output_times_s"]],
                    "creep_a_pa_n_s": spec["creep_a_pa_n_s"]/5}
        for before, after in zip(result["samples"], calculate(rescaled)["samples"], strict=True):
            np.testing.assert_allclose(before["transient_stress_Pa"], after["transient_stress_Pa"], rtol=1e-10)

    def test_invalid_clock_is_rejected_by_real_cli(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary)
            inp, out = base / "request.json", base / "result.json"
            spec = request()
            spec["moment_history_s_Nm"][2][0] = 3.
            inp.write_text(json.dumps(spec), encoding="utf-8")
            result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "norton_bending.py"),
                                     str(inp), "--output", str(out)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("strictly increase", result.stderr)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()

