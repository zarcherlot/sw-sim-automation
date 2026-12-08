import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from wlf_plane_strain import solve


class WlfPlaneStrainTests(unittest.TestCase):
    def setUp(self):
        self.request = {
            "thermal_time_s": [0., .01, 1., 6.],
            "sample_times_s": [0., .007, .01, 1., 6.],
            "temperature_at_probes": {"hot": [100.] * 4, "cold": [0.] * 4},
            "temperature_unit": "F",
            "zero_strain_temperature": 0.,
            "wlf_reference_temperature": 70.,
            "wlf_c2_interval": {"value": 215., "unit": "F"},
            "wlf_c1": 4.92,
            "young_pa": 2.1e8,
            "poisson": .34,
            "alpha_per_K": 18e-6,
            "shear_relaxation_fraction": .67,
            "shear_relaxation_time_s": .85,
        }

    def test_temperature_step_matches_exact_relaxation(self):
        result = solve(self.request)
        bulk = self.request["young_pa"] / (3 * (1 - 2 * self.request["poisson"]))
        shear = self.request["young_pa"] / (2 * (1 + self.request["poisson"]))
        long = shear * (1 - self.request["shear_relaxation_fraction"])
        strain = 100 * 5 / 9 * self.request["alpha_per_K"]
        compressive_initial = -6 * bulk * shear * strain / (bulk + 4 * shear / 3)
        compressive_end = -6 * bulk * long * strain / (bulk + 4 * long / 3)
        rate = 10 ** (4.92 * 30 / 245) / .85 * (bulk + 4 * long / 3) / (bulk + 4 * shear / 3)
        for state in result["samples"]:
            t = state["time_s"]
            expected = compressive_end + (compressive_initial - compressive_end) * np.exp(-rate * t)
            self.assertAlmostEqual(state["probes"]["hot"]["transverse_normal_stress_pa"], expected, delta=2e-4)
            self.assertEqual(state["probes"]["cold"]["transverse_normal_stress_pa"], 0.)

    def test_temperature_scale_preserves_interval_and_stress(self):
        physical = solve(self.request)
        self.request["temperature_unit"] = "K"
        self.request["temperature_at_probes"] = {
            name: [(temp - 32) * 5 / 9 + 273.15 for temp in values]
            for name, values in self.request["temperature_at_probes"].items()}
        self.request["zero_strain_temperature"] = -32 * 5 / 9 + 273.15
        self.request["wlf_reference_temperature"] = (70 - 32) * 5 / 9 + 273.15
        self.request["wlf_c2_interval"] = {"value": 215 * 5 / 9, "unit": "K"}
        in_kelvin = solve(self.request)
        self.assertAlmostEqual(physical["wlf_c2_interval_K"], in_kelvin["wlf_c2_interval_K"], places=12)
        for a,b in zip(physical["samples"],in_kelvin["samples"]):
            self.assertAlmostEqual(a["probes"]["hot"]["transverse_normal_stress_pa"],
                                   b["probes"]["hot"]["transverse_normal_stress_pa"], delta=2e-6)

    def test_preserves_which_temperature_limit_enters_first_bracket(self):
        physical = solve(self.request)["samples"][1]
        self.request["temperature_at_probes"]["hot"][0] = 0.
        all_frames = solve(self.request)["samples"][1]
        self.assertEqual(all_frames["thermal_bracket_s"], [0., .01])
        self.assertAlmostEqual(all_frames["thermal_weights"][1], .7)
        self.assertEqual(all_frames["thermal_sampling"], "linear")
        self.assertAlmostEqual(all_frames["probes"]["hot"]["temperature"], 70.)
        self.assertEqual(physical["probes"]["hot"]["temperature"], 100.)
        self.assertGreater(all_frames["probes"]["hot"]["transverse_normal_stress_pa"],
                           physical["probes"]["hot"]["transverse_normal_stress_pa"])

    def test_rejects_extrapolation_and_invalid_wlf_branch(self):
        self.request["sample_times_s"] = [6.01]
        with self.assertRaisesRegex(ValueError, "within the thermal clock"):
            solve(self.request)
        self.request["sample_times_s"] = [6.]
        self.request["wlf_c2_interval"]["value"] = 20.
        with self.assertRaisesRegex(ValueError, "WLF pole"):
            solve(self.request)


if __name__ == "__main__":
    unittest.main()
