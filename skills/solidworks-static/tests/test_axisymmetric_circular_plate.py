import unittest
from pathlib import Path
import sys

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from axisymmetric_circular_plate import solve_curve


def pressure(radius, thickness, young, parameter):
    return parameter * young * (thickness / radius)**4


class CircularPlateTests(unittest.TestCase):
    def test_classical_linear_limit_and_uniform_load_history(self):
        radius, thickness, young, nu = 410., 3., 72000., 0.31
        p = pressure(radius, thickness, young, 1e-4)
        answer = solve_curve(radius, thickness, young, nu, [0., p, p], "released",
                             pseudo_time_s=[0., 2., 4.], direction_normal=-1)
        unloaded, loaded, plateau = answer["history"]
        rigidity = young * thickness**3 / (12*(1-nu**2))
        expected = -(5+nu)/(1+nu) * p*radius**4/(64*rigidity)
        self.assertEqual(unloaded["center_transverse_mm"], 0.)
        self.assertAlmostEqual(loaded["center_transverse_mm"] / expected, 1., places=6)
        self.assertEqual(plateau["center_transverse_mm"], loaded["center_transverse_mm"])
        self.assertEqual([row["fraction_of_final_pressure"] for row in answer["history"]], [0., 1., 1.])
        self.assertEqual(plateau["pseudo_time_s"], 4.)

    def test_released_rim_and_fixed_radial_control(self):
        radius, thickness, young, nu = 1000., 10., 2e6, 0.25
        loads = [0., 0.04, 0.1, 0.2, 0.4, 1., 2., 4.]
        # Strong and weak forms were separately recovered from the circular-plate audit.
        for edge, center, rim in (("released", 7.9333444336, -4.6280802618),
                                  ("fixed", 3.9089442840, 0.0)):
            with self.subTest(edge=edge):
                ans = solve_curve(radius, thickness, young, nu, loads, edge, direction_normal=-1)
                last = ans["history"][-1]
                self.assertAlmostEqual(last["center_abs_w_over_h"], center, places=6)
                self.assertAlmostEqual(last["rim_radial_mm"], rim, places=6)
                self.assertLess(last["max_relative_vertical_equilibrium_residual"], 5e-6)
                self.assertLess(last["relative_energy_identity_residual"], 1e-7)
                self.assertAlmostEqual(last["rim_radial_moment_dimensionless"], 0., places=7)
                if edge == "released":
                    self.assertAlmostEqual(last["rim_radial_membrane_N_per_mm"], 0., places=7)
                else:
                    self.assertGreater(last["rim_radial_membrane_N_per_mm"], 0.)
                field = np.asarray(ans["end_field"])
                self.assertAlmostEqual(field[0, 1], last["center_transverse_mm"], places=5)
                self.assertEqual(field[-1, 1], 0.)
                self.assertAlmostEqual(field[-1, 2], rim, places=6)

    def test_scale_invariance_and_signed_normal(self):
        radius, thickness, young = 250., 2., 71000.
        p = pressure(radius, thickness, young, 85.)
        first = solve_curve(radius, thickness, young, .28, [p], "released")["history"][-1]
        second = solve_curve(3*radius, 3*thickness, 2*young, .28, [2*p], "released",
                             direction_normal=-1)["history"][-1]
        self.assertAlmostEqual(first["p_R4_over_E_h4"], second["p_R4_over_E_h4"], places=10)
        self.assertAlmostEqual(second["center_transverse_mm"], -3*first["center_transverse_mm"], places=7)
        self.assertAlmostEqual(second["rim_radial_mm"], 3*first["rim_radial_mm"], places=7)


if __name__ == "__main__":
    unittest.main()
