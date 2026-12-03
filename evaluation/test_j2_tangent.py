from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from audit_j2_tangent import MANDEL_ORDER, audit


class J2TangentTest(unittest.TestCase):
    E = 160000.
    nu = 0.25
    sy = 175.
    Et = 32000.

    def setUp(self):
        self.G = self.E / (2 * (1 + self.nu))
        self.K = self.E / (3 * (1 - 2 * self.nu))
        self.H = 1 / (1 / self.Et - 1 / self.E)
        eye = np.array([1., 1., 1., 0., 0., 0.])
        self.vol = np.outer(eye, eye) / 3
        self.dev = np.eye(6) - self.vol
        self.elastic = 3 * self.K * self.vol + 2 * self.G * self.dev

    def fields(self, e, s, c, ep=None, alpha=0.):
        return dict(mandel_order=np.array(MANDEL_ORDER), strain_mandel=np.array(e),
                    prior_plastic_strain_mandel=np.zeros(6) if ep is None else ep,
                    prior_eq_plastic_strain=np.array(alpha), stress_MPa_mandel=s, tangent_MPa_mandel=c)

    def check(self, data):
        return audit(data, "", self.E, self.nu, self.sy, self.Et)

    def test_loading_and_elastic_unloading_from_same_plastic_strain(self):
        p = 220.
        alpha = (p - self.sy) / self.H
        direction = np.array([1., -.5, -.5, 0., 0., 0.])
        plastic = alpha * direction
        compliance = np.array([1., -self.nu, -self.nu, 0., 0., 0.]) / self.E
        strain = p * compliance + plastic
        stress = np.array([p, 0., 0., 0., 0., 0.])
        qtrial = p + 3 * self.G * alpha
        beta = p / qtrial
        C = (3 * self.K * self.vol + 2 * self.G * beta * self.dev -
             4 * self.G**2 * (1/(3*self.G + self.H) - alpha/qtrial) * np.outer(direction, direction))
        data = self.fields(strain, stress, C)
        result = self.check(data)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["plastically_loading_points"], 1)
        self.assertAlmostEqual(result["isotropic_hardening_MPa"], self.H)
        self.assertAlmostEqual(1 / np.linalg.inv(C)[0, 0], self.Et)

        data["tangent_MPa_mandel"] = self.elastic * (p/strain[0])/self.E
        self.assertEqual(self.check(data)["status"], "failed")
        p_unload = 170.
        data = self.fields(p_unload*compliance + plastic, stress*p_unload/p, self.elastic, plastic, alpha)
        result = self.check(data)
        self.assertEqual((result["status"], result["plastically_loading_points"]), ("passed", 0))

    def test_yield_transition_is_reported(self):
        state = np.array([self.sy, 0., 0., 0., 0., 0.])
        data = self.fields(np.linalg.solve(self.elastic, state), state, self.elastic)
        result = self.check(data)
        self.assertEqual(result["status"], "indeterminate")
        self.assertEqual(result["branch_crossing_points"], 1)
        self.assertIsNone(result["max_relative_tangent_frobenius_error"])

    def test_mandel_shear_and_data_validation(self):
        strain = np.array([0., 0., 0., .0002, .0001, -.0003])
        data = self.fields(strain, self.elastic @ strain, self.elastic)
        self.assertEqual(self.check(data)["status"], "passed")
        data["stress_MPa_mandel"] *= 0.5
        self.assertEqual(self.check(data)["status"], "failed")
        data["mandel_order"] = np.array(["xx", "yy", "zz", "xy", "xz", "yz"])
        with self.assertRaises(ValueError):
            self.check(data)


if __name__ == "__main__":
    unittest.main()
