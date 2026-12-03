import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from mixed_crack_opening import measure, reflected_lips


class MixedOpeningTests(unittest.TestCase):
    def setUp(self):
        self.tip = np.array([-3., 4., 8.])
        self.growth = np.array([2., 1., 2.]) / 3
        self.normal = np.array([-1., 2., 0.]) / np.sqrt(5)
        self.tangent = np.cross(self.growth, self.normal)
        r = np.array([0., .4, .8, 1.2, 1.6, 2.])
        self.points = self.tip - r[:, None] * self.growth
        self.expected = np.array([1.25, -.72, .37])
        e, nu = 73000., .22
        self.args = dict(tip_mm=self.tip, growth=self.growth, normal=self.normal, young_mpa=e, poisson=nu,
                         windows_mm=[(.4, 1.6), (.8, 2.)], coordinate_tol_mm=1e-8)
        apparent_m = self.expected + r[:, None] * np.array([.01, .02, -.03])
        factors = [e/(8*(1-nu**2)), e/(8*(1-nu**2)), e/(8*(1+nu))]
        local = apparent_m * np.sqrt(1000*r[:, None]/(2*np.pi)) / factors
        jump = local @ np.stack((self.normal, self.growth, self.tangent))
        # Nonzero average translation and tangential/normal background fields in the two parity sectors.
        mean = np.array([.123, -.204, .077]) + .003*self.points
        self.upper, self.lower = mean + jump/2, mean - jump/2
        self.reflection = np.eye(3) - 2*np.outer(self.normal, self.normal)
        self.even = (self.upper + self.lower @ self.reflection) / 2
        self.odd = (self.upper - self.lower @ self.reflection) / 2

    def test_signed_modes_and_units_in_rotated_frame(self):
        for mode, a, b in [("paired", self.upper, self.lower), ("reflection", self.even, self.odd)]:
            result = measure(self.points, a, self.points[::-1], b[::-1], representation=mode, **self.args)
            for fit in result["fits"]:
                np.testing.assert_allclose(fit["signed_K_MPa_sqrt_m"], self.expected, rtol=1e-11)
                np.testing.assert_allclose(fit["signed_K_MPa_sqrt_mm"], self.expected*np.sqrt(1000), rtol=1e-11)
            np.testing.assert_allclose(result["upper_u_mm"], self.upper, atol=1e-12)
            np.testing.assert_allclose(result["lower_u_mm"], self.lower, atol=1e-12)

    def test_sign_reversals_remain_visible(self):
        reversed_fit = measure(self.points, self.lower, self.points, self.upper, representation="paired", **self.args)
        np.testing.assert_allclose(reversed_fit["fits"][0]["signed_K_MPa_sqrt_m"], -self.expected)
        with self.assertRaisesRegex(ValueError,"Nonpositive signed opening"):
            measure(self.points, self.lower, self.points, self.upper, representation="paired", require_opening=True, **self.args)
        reversed_shear = measure(self.points, self.even, self.points, -self.odd, representation="reflection", **self.args)
        np.testing.assert_allclose(reversed_shear["fits"][0]["signed_K_MPa_sqrt_m"], self.expected*[1,-1,-1])
        with self.assertRaisesRegex(ValueError,"inward ray"):
            measure(self.points, self.upper, self.points, self.lower, representation="paired", **(self.args|{"growth":-self.growth}))

    def test_reject_mismatched_positions_and_unresolved_windows(self):
        for points, reason in [(self.points-.01*self.growth,"same undeformed"),
                               (self.points+.001*self.tangent,"inward ray"),
                               (np.repeat(self.points[:1],6,axis=0),"Duplicate")]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError,reason):
                measure(self.points,self.upper,points,self.lower,representation="paired",**self.args)
        with self.assertRaisesRegex(ValueError,"three distinct"):
            measure(self.points,self.upper,self.points,self.lower,representation="paired",**(self.args|{"windows_mm":[(.2,.9)]}))

    def test_free_and_continuous_reflection_components(self):
        # Pure tangential even field plus pure normal odd field is continuous on the reflection plane.
        even = np.stack((self.growth, 2*self.tangent))
        odd = np.stack((.5*self.normal, -self.normal))
        up, low = reflected_lips(even, odd, self.normal)
        np.testing.assert_allclose(up,low,atol=1e-12)
        up, low = reflected_lips(odd, even, self.normal)
        self.assertGreater(np.linalg.norm(up-low), 1)
