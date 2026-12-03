import sys
import unittest
from pathlib import Path

import numpy as np
from scipy.integrate import quad

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"skills/solidworks-static/scripts"))
from elliptical_front_j import QuarterEllipse, check_mirror_plane, clearance, lip_trace, quadratic_bounds, volume_density


class EllipticalFrontTests(unittest.TestCase):
    def test_half_mesh_and_rotation_must_share_the_mirror_plane(self):
        curve = QuarterEllipse(dict(center_mm=[2, 3, 4], start_axis_mm=[0, 0, 3],
                                    end_axis_mm=[5, 0, 0], upper_normal=[0, 1, 0]))
        points = np.array([[2, 3, 4], [6, 7, 4]])
        spin = dict(kind="centrifugal", omega_rad_s=10, axis=[0, 0, 1], axis_point_mm=[8, 3, 5])
        check_mirror_plane(points, curve, spin, 1e-7)
        check_mirror_plane(points, curve, dict(spin, axis=[0, 1, 0], axis_point_mm=[2, 7, 2]), 1e-7)
        with self.assertRaisesRegex(ValueError, "upper half-mesh"):
            check_mirror_plane(np.vstack((points, [2, 2, 4])), curve, spin, 1e-7)
        for bad in (dict(spin, axis_point_mm=[8, 3.02, 5]), dict(spin, axis=[0, .6, .8])):
            with self.assertRaisesRegex(ValueError, "invariant"):
                check_mirror_plane(points, curve, bad, 1e-7)

    def test_arclength_origin_and_outward_frame(self):
        curve = QuarterEllipse(dict(center_mm=[1., -5., 4.], start_axis_mm=[0., 8., 0.],
                                    end_axis_mm=[0., 0., -3.], upper_normal=[1., 0., 0.]))
        theta = .31
        np.testing.assert_allclose(curve.point(0), [1., 3., 4.])
        expected = quad(lambda t: np.hypot(8*np.sin(t), 3*np.cos(t)), 0., theta)[0]
        self.assertAlmostEqual(curve.arc(theta), expected)
        growth, tangent, speed = curve.frame(theta)
        self.assertAlmostEqual(growth @ tangent, 0.)
        self.assertGreater(growth @ (curve.point(theta)-curve.center), 0.)
        np.testing.assert_allclose(tangent*speed, [0., -8*np.sin(theta), -3*np.cos(theta)])

    def test_support_clearance_accounts_for_both_lengths(self):
        wall = dict(name="cut", point_mm=[0., 0., 0.], inward_normal=[1., 0., 0.])
        growth, tangent = np.array([.6, .8, 0.]), np.array([-.8, .6, 0.])
        opening = np.array([0., 0., 1.])
        tip = np.array([4., 2., 0.])
        result = clearance(tip, growth, tangent, opening, [wall], 2., 1.)[0]
        self.assertAlmostEqual(result["domain_clearance_lower_bound_mm"], 2.)
        self.assertAlmostEqual(result["rear_ray_plane_intersection_mm"], 4/.6)
        with self.assertRaisesRegex(ValueError, "exterior wall"):
            clearance(tip, growth, tangent, opening, [wall], 2., 4.)

    def test_quarter_point_upper_lip_interpolation_and_boundary(self):
        xy = np.array([[0, 0], [-2, 0], [0, 2], [-.5, 0], [-1, 1], [0, .5]])
        pts = np.column_stack((xy, np.zeros(6)))
        u = np.zeros_like(pts)
        # On the rear edge x=-2*t^2, uy along the normal is t.
        u[:, 2] = [0, 1, 0, .5, .5, 0]
        wall = [dict(rear_ray_plane_intersection_mm=2.)]
        values, sign = lip_trace(pts, u, np.arange(6)[None], np.zeros(3), np.eye(3)[0],
                                 np.eye(3)[1], np.eye(3)[2], [.08, .5, 1.62], wall, 1e-9)
        np.testing.assert_allclose([v["upper_u_mm"] for v in values], [.2, .5, .9])
        self.assertEqual(sign, 1)
        with self.assertRaisesRegex(ValueError, "rear ray"):
            lip_trace(pts, u, np.arange(6)[None], np.zeros(3), *np.eye(3), [2.01], wall, 1e-9)

    def test_quadratic_candidate_bounds_include_overshoot(self):
        # A curved quadratic edge can exceed the largest y coordinate of its three nodes.
        pts = np.array([[[0., 0.], [1., 1.], [0., -1.], [.5, .9], [.5, 0.], [0., -.5]]])
        _, hi = quadratic_bounds(pts, ((0, 1), (1, 2), (2, 0)))
        self.assertGreater(hi[0, 1], pts[:, :, 1].max())

    def test_spin_about_offset_axis(self):
        body = dict(kind="centrifugal", density_kg_m3=8000., omega_rad_s=250.,
                    axis_point_mm=[3., 9., 12.], axis=[0., 1., 0.])
        b = volume_density(np.array([[13., 21., -8.], [3., -4., 12.]]), body)
        np.testing.assert_allclose(b, [[.005, 0., -.01], [0., 0., 0.]])


if __name__ == "__main__":
    unittest.main()
