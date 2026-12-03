import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from crack_opening import measure


class CrackOpeningTests(unittest.TestCase):
    def setUp(self):
        self.tip = np.array([3., -8., 7.])
        self.growth = np.array([1., 2., 2.])/3
        self.normal = np.array([0., 1., -1.])/np.sqrt(2)
        self.tangent = np.cross(self.growth, self.normal)
        self.E, self.nu, self.K = 70000., .25, 7.3
        self.args = dict(tip_mm=self.tip, growth=self.growth, normal=self.normal, young_mpa=self.E,
                         poisson=self.nu, windows_mm=[(.06, 1.4), (.01, .7)], samples=13,
                         coordinate_tol_mm=1e-8, tip_u_tol_mm=1e-12)
        self.faces = np.array([[0, 1, 2, 3, 4, 5]])

    def field(self, f, quadratic=False):
        radius = np.array([0., 2., 0., 2*f, 1., 0.])
        side = np.array([0., 0., 1., 0., .5, .5])
        x = self.tip - radius[:,None]*self.growth + side[:,None]*self.tangent
        c = 4*self.K*(1-self.nu**2)/(self.E*np.sqrt(2*np.pi))
        un = c*(radius+.1*radius**2 if quadratic else np.sqrt(radius))
        u = un[:,None]*self.normal + .001*self.tangent + .002*radius[:,None]*self.growth
        return x, u

    def test_quarter_point_rotated_normal_and_reversed_connectivity(self):
        x, u = self.field(.25)
        node_ids = np.array([91, 20, 38, 4, 45, 6])
        reversed_face = node_ids[self.faces[:, [1,0,2,3,5,4]]]
        r = measure(x, u, reversed_face, node_ids=node_ids, tip_fraction=.25, **self.args)
        self.assertEqual(len(r["fits"]), 2)
        for fit in r["fits"]:
            self.assertAlmostEqual(fit["K_I_MPa_sqrt_mm"], self.K, places=9)
            np.testing.assert_allclose(fit["apparent_K_MPa_sqrt_mm"], self.K, atol=1e-10)
        np.testing.assert_allclose(r["e3_tangent"], self.tangent)

    def test_regular_midpoint_physical_quadratic_displacement(self):
        x, u = self.field(.5, quadratic=True)
        got = measure(x, u, self.faces, tip_fraction=.5, **self.args)["fits"][0]
        r = np.array(got["sample_r_mm"])
        c = 4*self.K*(1-self.nu**2)/(self.E*np.sqrt(2*np.pi))
        np.testing.assert_allclose(got["opening_jump_mm"], 2*c*(r+.1*r**2), atol=2e-16)

    def test_invalid_signed_opening_and_material(self):
        x, u = self.field(.25)
        for changes, reason in [({"normal":-self.normal},"Nonpositive signed opening"),
                                ({"normal":self.growth},"orthogonal"),
                                ({"poisson":.5},"elasticity"),
                                ({"windows_mm":[(.1,2.2)]},"beyond"),
                                ({"windows_mm":[(0.,1.)]},"positive ordered")]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError,reason):
                measure(x, u, self.faces, **(self.args|changes))

    def test_folded_off_ray_and_misdeclared_edge(self):
        x, u = self.field(.2)
        with self.assertRaisesRegex(ValueError,"Nonmonotone"):
            measure(x, u, self.faces, **self.args)
        x, u = self.field(.25)
        with self.assertRaisesRegex(ValueError,"declared fraction"):
            measure(x, u, self.faces, tip_fraction=.5, **self.args)
        x[3] += .1*self.tangent
        with self.assertRaisesRegex(ValueError,"curves away"):
            measure(x, u, self.faces, **self.args)

    def test_disconnected_coincident_edges_and_unknown_ids(self):
        x, u = self.field(.5)
        faces = np.vstack((self.faces, self.faces+6))
        with self.assertRaisesRegex(ValueError,"overlapping"):
            measure(np.vstack((x,x)), np.vstack((u,u)), faces, **self.args)
        with self.assertRaisesRegex(ValueError,"Unknown node ID"):
            measure(x,u,self.faces+1,node_ids=np.arange(6),**self.args)
