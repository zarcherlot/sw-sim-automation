"""Regression tests for the solid buckling mesh and preload checks."""

from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path
import unittest

if find_spec('numpy') is None or find_spec('scipy') is None:
    raise unittest.SkipTest('Solid buckling regressions require NumPy and SciPy')

import numpy as np


_script = Path(__file__).resolve().parents[1] / 'skills/solidworks-static/scripts/solid_buckling.py'
_spec = spec_from_file_location('solid_buckling', _script)
buckling = module_from_spec(_spec)
_spec.loader.exec_module(buckling)


class StraightTet10Tests(unittest.TestCase):
    def setUp(self):
        x = np.float32(0.20)
        spacing = np.spacing(x)
        far_x = x + np.float32(1_000_001) * spacing
        corners = np.array([[x, .025, .00075], [far_x, .025, .00075],
                            [x, .027, .00075], [x, .025, .00175]], dtype=np.float32).astype(float)
        expected_mid = np.array([(corners[i] + corners[j]) / 2 for i, j in buckling.EDGES])
        native_mid = expected_mid.astype(np.float32)
        native_mid[0, 0] = expected_mid[0, 0] - 1.5 * spacing
        self.xyz = np.vstack((corners, native_mid.astype(float))) * 1000
        self.tet = np.array([[0, 1, 2, 3, 9, 4, 7, 6, 8, 5]])

    def test_single_precision_export_recovers_unique_midside_order(self):
        audit = buckling.order_straight_tet10(self.xyz, self.tet)
        self.assertTrue(audit['float32_metres_roundtrip'])
        self.assertGreater(audit['maximum_midpoint_deviation_mm'], 1e-7 * np.abs(self.xyz).max())
        self.assertLessEqual(audit['maximum_midpoint_deviation_mm'], audit['limit_mm'])
        np.testing.assert_array_equal(self.tet, np.arange(10).reshape(1, 10))

    def test_nonquantized_coordinates_keep_the_original_limit(self):
        self.xyz[0, 1] += 5e-10
        with self.assertRaisesRegex(ValueError, 'straight-sided Tet10'):
            buckling.order_straight_tet10(self.xyz, self.tet)

    def test_single_precision_does_not_admit_curvature(self):
        curved_z_metres = np.float32((self.xyz[4, 2] + .001) / 1000)
        self.xyz[4, 2] = float(curved_z_metres) * 1000
        with self.assertRaisesRegex(ValueError, 'straight-sided Tet10'):
            buckling.order_straight_tet10(self.xyz, self.tet)


class MomentBalanceTests(unittest.TestCase):
    def setUp(self):
        self.xyz_mm = np.array([[0, 0, 0], [1000, 0, 0], [0, 1000, 0], [1000, 1000, 0]])
        self.force_N = np.array([[0, 10, 0], [0, -10, 0], [0, 0, 0], [0, 0, 0]])
        self.reaction_N = np.array([[0, 0, 0], [0, 0, 0], [0, -10, 0], [0, 10, 0]])

    def test_balanced_force_couples_after_origin_translation(self):
        row = buckling.moment_balance(self.xyz_mm + 10**9, self.force_N, self.reaction_N, 20, 1e-6)
        np.testing.assert_allclose(row['applied_moment_about_origin_N_m'], [0, 0, -10])
        np.testing.assert_allclose(row['total_reaction_moment_about_origin_N_m'], [0, 0, 10])
        self.assertAlmostEqual(row['moment_residual_about_center_N_m'], 0)

    def test_zero_net_force_with_unbalanced_moment_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Moment balance failed'):
            buckling.moment_balance(self.xyz_mm, self.force_N, -self.reaction_N, 20, 1e-6)

    def test_native_wrench_is_independent_of_the_applied_and_independent_reaction(self):
        manifest = {'native_reaction_force_N': [-8, 0, 0], 'native_reaction_moment_about_origin_N_m': [0, -3, 0]}
        static = {'applied_global_N': [10, 0, 0], 'applied_moment_about_origin_N_m': [0, 4, 0],
                  'total_reaction_global_N': [-9, 0, 0], 'total_reaction_moment_about_origin_N_m': [0, -4.5, 0]}
        self.assertIsNone(buckling.compare_native_wrench({}, static))
        with self.assertRaisesRegex(ValueError, 'Incomplete native reaction wrench'):
            buckling.compare_native_wrench({'native_reaction_force_N': [-8, 0, 0]}, static)
        observed = buckling.compare_native_wrench(manifest, static)
        self.assertEqual(observed['force_closure_norm_N'], 2)
        self.assertEqual(observed['moment_closure_about_origin_norm_N_m'], 1)
        self.assertEqual(observed['force_difference_from_independent_norm_N'], 1)
        self.assertEqual(observed['moment_difference_from_independent_norm_N_m'], 1.5)


class Tet10LoadsTests(unittest.TestCase):
    def setUp(self):
        self.corners = np.array([[3., -4., 5.], [5., -4., 5.], [3., -1., 5.], [3., -4., 9.]])
        mids = [(self.corners[i] + self.corners[j]) / 2 for i, j in buckling.EDGES]
        self.xyz = np.vstack((self.corners, mids))
        self.tet = np.arange(10).reshape(1, 10)
        self.ids = np.arange(1, 11)
        self.body = {'kind': 'body_force', 'name': 'gravity', 'density_kg_m3': 7900, 'acceleration_m_s2': [0, 0, -10],
                     'density_force_N_mm3': [0, 0, -7.9e-5]}

    def test_constant_body_force_integrates_consistent_nodal_load_and_moment(self):
        density_force = np.array([0.6, -1., 2.5])
        nodal, volume = buckling.apply_uniform_body_force(self.xyz, self.tet, density_force)
        self.assertAlmostEqual(volume, 4)
        np.testing.assert_allclose(nodal[:4], np.tile(-volume * density_force / 20, (4, 1)))
        np.testing.assert_allclose(nodal[4:], np.tile(volume * density_force / 5, (6, 1)))
        np.testing.assert_allclose(nodal.sum(axis=0), volume * density_force)
        np.testing.assert_allclose(np.cross(self.xyz / 1000, nodal).sum(axis=0),
                                   np.cross(self.corners.mean(axis=0) / 1000, volume * density_force))

    def test_signed_planar_traction_and_gravity_are_superposed(self):
        traction = np.array([2., 3., -5.])
        force = {'kind': 'pressure', 'name': 'traction', 'nodes': [1, 2, 3, 5, 6, 8],
                 'area_mm2': 3., 'traction_MPa': traction.tolist()}
        fixture = {'kind': 'restraint', 'nodes': [1, 3, 4, 6, 7, 10], 'components': [0, 1, 2]}
        manifest = {'volume_mm3': 4., 'boundaries': [fixture, force]}
        _, _, face, _ = buckling.apply_boundaries(manifest, self.ids, self.xyz, self.tet)
        expected = np.zeros_like(self.xyz)
        expected[[4, 5, 7]] = traction
        np.testing.assert_allclose(face, expected)
        manifest['boundaries'].append(self.body)
        _, _, combined, loads = buckling.apply_boundaries(manifest, self.ids, self.xyz, self.tet)
        weight = np.array([0., 0., -0.000316])
        np.testing.assert_allclose((combined - face).sum(axis=0), weight)
        np.testing.assert_allclose(loads[0]['resultant_global_N'], 3 * traction)
        np.testing.assert_allclose(loads[1]['resultant_global_N'], weight)

    def test_body_force_requires_matching_density_and_whole_volume(self):
        fixture = {'kind': 'restraint', 'nodes': [1, 3, 4, 6, 7, 10], 'components': [0, 1, 2]}
        body = dict(self.body, density_force_N_mm3=[0, 0, 7.9e-5])
        with self.assertRaisesRegex(ValueError, 'Body-force density differs'):
            buckling.apply_boundaries({'volume_mm3': 4., 'boundaries': [fixture, body]}, self.ids, self.xyz, self.tet)
        with self.assertRaisesRegex(ValueError, 'does not cover'):
            buckling.apply_boundaries({'volume_mm3': 5., 'boundaries': [fixture, self.body]}, self.ids, self.xyz, self.tet)
