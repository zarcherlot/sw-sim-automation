"""Observable equilibrium, displacement and energy checks for the section control."""
from math import cos, sin
from pathlib import Path
import sys
import unittest

from scipy.integrate import quad

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from rectangular_bending import CURRENT_COUPLE, FIXED_TRACTION, calculate


def request(curve, moments):
    return {"schema_version": 1, "length_unit": "mm", "force_unit": "N", "length": 33.,
            "width": 5., "depth": 4., "stress_strain": curve,
            "loads": [{"id": str(i), "moment": moment, "mode": mode}
                      for i, (moment, mode) in enumerate(moments)]}


class RectangularBendingTests(unittest.TestCase):
    def test_signed_linear_limit_and_zero_load(self):
        curve = [[0.,0.],[.04,4200.]]
        rigidity = 105000. * 5. * 4.**3 / 12.
        moment = 2470.
        spec = request(curve,[(moment,CURRENT_COUPLE),(-moment,CURRENT_COUPLE),(0.,CURRENT_COUPLE)])
        positive, negative, zero = calculate(spec)["results"]
        rotation = moment / rigidity * 33.
        self.assertAlmostEqual(positive["end_rotation_rad"], rotation, places=14)
        self.assertAlmostEqual(positive["tip_transverse_displacement"],
                               33. * (1-cos(rotation)) / rotation, places=12)
        self.assertAlmostEqual(positive["tip_axial_change"], 33. * (sin(rotation)/rotation-1), places=12)
        self.assertAlmostEqual(positive["strain_energy"], .5 * 33. * moment**2 / rigidity, places=12)
        self.assertEqual(negative["tip_transverse_displacement"], -positive["tip_transverse_displacement"])
        self.assertEqual(negative["strain_energy"], positive["strain_energy"])
        self.assertEqual(zero["tip_transverse_displacement"], 0.)

    def test_fixed_direction_reduces_current_couple_via_co_rotated_arm(self):
        curve = [[0.,0.],[.1,9500.]]
        moment = 95000.
        rows = calculate(request(curve,[(moment,CURRENT_COUPLE),(moment,FIXED_TRACTION)]))["results"]
        current, fixed = rows
        theta = fixed["end_rotation_rad"]
        ei = 95000. * 5. * 4.**3 / 12.
        self.assertLess(theta,current["end_rotation_rad"])
        self.assertLess(fixed["tip_transverse_displacement"],current["tip_transverse_displacement"])
        self.assertAlmostEqual(fixed["section_moment"], ei * theta / 33., places=8)
        self.assertAlmostEqual(fixed["section_moment"], moment*cos(theta), places=8)

    def test_multiple_intervals_match_direct_fiber_quadrature_and_energy_derivative(self):
        curve = [[0.,0.],[.001,75.],[.002,400.],[.006,580.],[.1,15000.]]
        known_strain = .004
        half = 2.

        def stress(e):
            for (l, s), (r, sr) in zip(curve,curve[1:]):
                if l <= e <= r:
                    return s + (sr-s)*(e-l)/(r-l)
            raise AssertionError("Quadrature outside test curve")

        breaks = [half*p[0]/known_strain for p in curve[1:] if p[0] < known_strain]
        moment = 10. * quad(lambda y: y*stress(known_strain*y/half),0,half,points=breaks)[0]
        row, = calculate(request(curve,[(moment,CURRENT_COUPLE)]))["results"]
        self.assertAlmostEqual(row["outer_strain_magnitude"],known_strain,places=13)
        self.assertAlmostEqual(row["fraction_beyond_first_segment_of_depth"],.75,places=12)
        self.assertAlmostEqual(row["moment_balance_residual"],0.,places=8)
        self.assertGreater(row["strain_energy"],0.)
        eps = .01
        before, after = calculate(request(curve,[(moment-eps,CURRENT_COUPLE),(moment+eps,CURRENT_COUPLE)]))["results"]
        derivative = (after["strain_energy"]-before["strain_energy"]) / (after["end_rotation_rad"]-before["end_rotation_rad"])
        self.assertAlmostEqual(derivative,moment,places=5)

    def test_range_and_monotonicity(self):
        with self.assertRaisesRegex(ValueError,"strain range"):
            calculate(request([[0.,0.],[.002,32.]],[(8000.,CURRENT_COUPLE)]))
        with self.assertRaisesRegex(ValueError,"must start"):
            calculate(request([[0.,1.],[.002,32.]],[(0.,CURRENT_COUPLE)]))
        with self.assertRaisesRegex(ValueError,"must both increase"):
            calculate(request([[0.,0.],[.002,32.],[.003,31.]],[(0.,CURRENT_COUPLE)]))
        with self.assertRaisesRegex(ValueError,"finite"):
            calculate(request([[0.,0.],[.002,32.]],[(float("nan"),CURRENT_COUPLE)]))

    def test_force_and_length_unit_change_preserves_physical_response(self):
        curve = [[0.,0.],[.001,100.],[.01,500.]]
        spec = request(curve,[(3150.,FIXED_TRACTION)])
        metric_in_mm, = calculate(spec)["results"]
        metric_spec = {**spec, "length_unit":"m", "force_unit":"kN", "length":.033,"width":.005,
                       "depth":.004,"stress_strain":[[e,1000*s] for e,s in curve],
                       "loads":[{"id":"0","moment":.00315,"mode":FIXED_TRACTION}]}
        metric_in_m, = calculate(metric_spec)["results"]
        self.assertAlmostEqual(metric_in_mm["tip_transverse_displacement"],1000*metric_in_m["tip_transverse_displacement"],
                               places=12)
        self.assertAlmostEqual(metric_in_mm["strain_energy"],1e6*metric_in_m["strain_energy"],places=10)
