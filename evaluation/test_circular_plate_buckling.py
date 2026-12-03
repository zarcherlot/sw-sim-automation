"""Regression for rotational boundary conditions, radial loads and mode indexing."""
from importlib.util import find_spec, module_from_spec, spec_from_file_location
from pathlib import Path
import math
import unittest

if find_spec("scipy") is None:
    raise unittest.SkipTest("Circular-plate analytic branches require SciPy.")

from scipy.special import jv, jvp

path = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/circular_plate_buckling.py"
spec = spec_from_file_location("circular_plate_buckling", path)
plate = module_from_spec(spec)
spec.loader.exec_module(plate)


class CircularPlateTests(unittest.TestCase):
    def test_reconstructed_rotation_or_moment_vanishes_at_the_rim(self):
        for nu in (-.75, 0., .35, .49):
            data = plate.spectrum(80., .4, 7e4, nu, 10)
            for support, rows in data["first_positive_by_order"].items():
                for row in rows:
                    m, x = row["order"], row["root"]
                    # w(s) = J_m(xs) - J_m(x)*s^m, s=r/R. w(1)=0 by construction.
                    slope = x*jvp(m, x) - m*jv(m, x)
                    curvature = x*x*jvp(m, x, 2) - m*(m-1)*jv(m, x)
                    boundary = slope if support == "clamped" else curvature + nu*slope
                    self.assertAlmostEqual(boundary, 0., places=10)
                self.assertEqual(data["minimum_among_examined"][support]["order"], 0)
            self.assertAlmostEqual(data["first_positive_by_order"]["clamped"][0]["root"],
                                   3.8317059702075125, places=12)

    def test_units_geometry_and_reference_load_scaling(self):
        baseline = plate.spectrum(100., .5, 2e5, .3, 3)
        scaled = plate.spectrum(200., 1., 6e5, .3, 3, 5.)
        for key in baseline["minimum_among_examined"]:
            a, b = (v["minimum_among_examined"][key] for v in (baseline, scaled))
            self.assertAlmostEqual(b["edge_load_N_per_mm"]/a["edge_load_N_per_mm"], 6.)
            self.assertAlmostEqual(b["load_factor"]/a["load_factor"], 6/5)
        self.assertEqual(scaled["reference"]["outer_face_pressure_MPa"], 5.)
        self.assertAlmostEqual(scaled["reference"]["integrated_radial_load_magnitude_N"], 2000*math.pi)

    def test_near_auxetic_limit_and_invalid_inputs(self):
        x = plate.simply_supported_root(0, -1. + 1.e-10)
        # Near nu=-1 the m=0 characteristic gives x^2 ~ 4*(1+nu).
        self.assertAlmostEqual(x*x/(4*(1+(-1.+1.e-10))), 1., places=7)
        for args in ((0,1,1,.3,0), (1,0,1,.3,0), (1,1,0,.3,0), (1,1,1,.5,0),
                     (1,1,1,-1,0), (1,1,1,.3,-1), (1,1,1,.3,0,0)):
            with self.assertRaises(ValueError):
                plate.spectrum(*args)


if __name__ == "__main__":
    unittest.main()
