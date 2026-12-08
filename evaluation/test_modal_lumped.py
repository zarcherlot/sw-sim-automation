import math
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from modal_lumped import solve


class AxialTwoMassModes(unittest.TestCase):
    def solve(self, masses, ground, coupling, units="SI"):
        return solve({
            "unit_system": units, "coordinate_ids": ["left", "right"], "masses": masses,
            "ground_stiffnesses": ground, "coupling_stiffness": coupling,
        })

    def test_symmetric_pair_has_the_expected_phases_and_balances(self):
        result = self.solve([2., 2.], [10., 10.], 7.)
        self.assertEqual(result["stiffness_matrix_N_per_m"], [[17., -7.], [-7., 17.]])
        np.testing.assert_allclose(result["mass_orthogonality_gram"], np.eye(2), atol=1e-14)
        for mode, expected_lambda, expected_phase in zip(result["modes"], [5., 12.], ["in_phase", "out_of_phase"]):
            self.assertAlmostEqual(mode["eigenvalue_rad2_s2"], expected_lambda)
            self.assertAlmostEqual(mode["hz"], math.sqrt(expected_lambda) / (2 * math.pi))
            self.assertEqual(mode["phase"], expected_phase)
            self.assertLess(mode["scaled_eigen_residual"], 1e-14)
            self.assertLess(mode["scaled_net_force_residual"], 1e-14)

    def test_ips_is_force_based_and_handles_unequal_masses_and_grounding(self):
        result = self.solve([1., 1.8], [25., 40.], 19., "IPS")
        np.testing.assert_allclose(result["masses_kg"], [175.12683524647636, 315.22830344365745],
                                   rtol=1e-13, atol=0)
        roots = np.sort(np.roots([1.8, -(44. * 1.8 + 59.), 44. * 59. - 19. ** 2]))
        np.testing.assert_allclose([row["eigenvalue_rad2_s2"] for row in result["modes"]], roots, rtol=1e-13)

    def test_free_translation_and_weak_grounding_have_distinct_classification(self):
        result = self.solve([3., 7.], [0., 0.], 100.)
        self.assertEqual(result["rigid_body_mode_count"], 1)
        self.assertEqual(result["modes"][0]["hz"], 0)
        self.assertEqual(result["modes"][0]["classification"], "rigid_body")
        self.assertEqual(result["modes"][0]["phase"], "in_phase")
        result = self.solve([3., 7.], [2e-20, 0.], 100.)
        self.assertEqual(result["rigid_body_mode_count"], 0)
        self.assertAlmostEqual(result["modes"][0]["eigenvalue_rad2_s2"] / 2e-21, 1.)

    def test_degenerate_uncoupled_pair_does_not_assign_phases(self):
        result = self.solve([1., 2.], [5., 10.], 0.)
        self.assertTrue(result["repeated_eigenvalue"])
        self.assertEqual(result["rigid_body_mode_count"], 0)
        self.assertEqual([m["phase"] for m in result["modes"]],
                         ["undetermined_within_repeated_eigenspace"] * 2)

    def test_ambiguous_mass_units_or_nonphysical_data_are_rejected(self):
        for args in [([1., 2.], [5., 10.], 1., "lbm"), ([0., 2.], [5., 10.], 1., "SI"),
                     ([1., 2.], [5., -2.], 1., "SI"), ([1., 2.], [5., 10.], True, "SI")]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.solve(*args)


class SerialMassModes(unittest.TestCase):
    def card(self, ground=(1., 0., 0.), couplings=(1., 1.)):
        return {
            "unit_system": "SI", "coordinate_ids": ["lower", "middle", "upper"], "masses": [1., 1., 1.],
            "ground_stiffnesses": list(ground), "coupling_stiffnesses": list(couplings),
        }

    def test_three_mass_spectrum_matches_fixed_free_chain(self):
        result = solve(self.card())
        np.testing.assert_array_equal(result["stiffness_matrix_N_per_m"], [[2., -1., 0.], [-1., 2., -1.], [0., -1., 1.]])
        np.testing.assert_allclose(result["mass_orthogonality_gram"], np.eye(3), atol=1e-14)
        self.assertEqual(result["rigid_body_mode_count"], 0)
        for i, mode in enumerate(result["modes"], 1):
            angle = (2*i-1)*math.pi/7
            self.assertAlmostEqual(mode["eigenvalue_rad2_s2"], 2-2*math.cos(angle))
            shape = np.sin(angle*np.arange(1, 4))
            np.testing.assert_allclose(mode["eigenvector_unit_peak"], shape / np.max(np.abs(shape)), atol=1e-14)
            self.assertLess(mode["scaled_eigen_residual"], 1e-14)
            self.assertLess(mode["scaled_net_force_residual"], 1e-14)

    def test_each_disconnected_ungrounded_group_contributes_one_rigid_mode(self):
        result = solve(self.card(ground=(0., 0., 0.), couplings=(2., 0.)))
        self.assertEqual(result["rigid_body_mode_count"], 2)
        np.testing.assert_allclose([row["eigenvalue_rad2_s2"] for row in result["modes"]], [0., 0., 4.], atol=1e-14)
        self.assertEqual([row["phase"] for row in result["modes"]], [
            "undetermined_within_repeated_eigenspace", "undetermined_within_repeated_eigenspace", "out_of_phase",
        ])
        for mode in result["modes"]:
            self.assertLess(mode["scaled_eigen_residual"], 1e-14)

    def test_small_grounding_preserves_a_positive_first_mode(self):
        result = solve(self.card(ground=(3e-20, 0., 0.)))
        self.assertEqual(result["rigid_body_mode_count"], 0)
        np.testing.assert_allclose(result["modes"][0]["eigenvalue_rad2_s2"], 1e-20, rtol=5e-6, atol=0)

    def test_ambiguous_or_incomplete_link_lists_are_rejected(self):
        for changes in ({"coupling_stiffness": 2.}, {"coupling_stiffnesses": [1.]},
                        {"coordinate_ids": ["base", "middle", "middle"]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                solve({**self.card(), **changes})


if __name__ == "__main__":
    unittest.main()
