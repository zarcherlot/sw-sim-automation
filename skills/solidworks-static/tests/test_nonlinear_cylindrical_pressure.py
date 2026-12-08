import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from nonlinear_cylindrical_pressure import solve_panel
from nonlinear_equilibrium_curve import analyze_path
from nonlinear_flat_plate import RectangularPlate, solve_curve


class CylindricalPressureTests(unittest.TestCase):
    def test_curved_condensed_tangent_matches_force_derivative(self):
        model = RectangularPlate(3, 32, 0.22, 1.36, "locked", "clamped",
                                 circumferential_strain_coefficient=4.1)
        w = np.linspace(-0.11, 0.07, 9)
        direction = np.sin(np.arange(9) + 0.7)
        stiffness = model.state(w, -3.1, tangent=True)[3]
        delta = 1e-6
        positive = model.state(w + delta * direction, -3.1)[0]
        negative = model.state(w - delta * direction, -3.1)[0]
        np.testing.assert_allclose(stiffness @ direction, (positive - negative)/(2*delta), rtol=2e-8, atol=1e-8)
        np.testing.assert_allclose(stiffness, stiffness.T, atol=1e-10, rtol=0)

    def test_rectangular_panel_scaling_and_clamped_edges(self):
        depths = np.linspace(0, 3, 31)
        original = solve_panel(190., 150., 2600., 3.2, 59500., .22, depths, modes=3)
        doubled = solve_panel(380., 300., 5200., 6.4, 59500., .22, 2*depths, modes=3)
        base = original["path"][-1]
        transformed = doubled["path"][-1]
        self.assertLess(base["radial_center_mm"], 0)
        self.assertLess(base["pressure_radial_pa"], 0)
        self.assertAlmostEqual(transformed["pressure_inward_pa"] / base["pressure_inward_pa"], 1., places=10)
        self.assertAlmostEqual(2*transformed["inward_pressure_slope_pa_per_mm"] /
                               base["inward_pressure_slope_pa_per_mm"], 1., places=10)
        self.assertAlmostEqual(transformed["work_n_mm"] / base["work_n_mm"], 8., places=9)
        self.assertLess(original["maximum_work_gap_over_maximum_energy"], 2e-4)
        self.assertLess(original["maximum_generalized_residual_inf_n"], 1e-6)
        for edge in original["last_load_physical_edges"].values():
            self.assertLess(edge["max_abs_transverse_over_h"], 1e-13)
            self.assertLess(edge["max_abs_transverse_normal_slope"], 1e-14)
            self.assertLess(max(edge["max_abs_inplane_displacement_mm"]), 1e-13)

    def test_infinite_radius_limit_matches_pressure_controlled_flat_plate(self):
        result = solve_panel(190., 150., 1e12, 3.2, 59500., .22, np.linspace(0, .6, 7), modes=3)
        pressure_mpa = result["path"][-1]["pressure_inward_pa"] / 1e6
        recovered = solve_curve(380., 300., 3.2, 59500., .22, [0., pressure_mpa], "locked",
                                modes=3, direction_z=-1, transverse_boundary="clamped")
        self.assertAlmostEqual(recovered["history"][-1]["w_center_mm"], -.6, places=8)

    def test_two_folds_on_a_distinct_rectangular_panel(self):
        # This panel has reversed tangent signs on a center-parameterized interval.
        args = (210., 234., 1300., 2.8, 59500., .22)
        levels = [solve_panel(*args,np.linspace(0., 7., states+1),modes=modes)
                  for modes,states in ((5,70),(7,140))]
        for result in levels:
            first,second=result["folds_bracketed_by_sampled_tangents"]
            self.assertEqual((first["kind"],second["kind"]),("maximum","minimum"))
            self.assertGreater(first["pressure_inward_pa"],second["pressure_inward_pa"])
            target=.5*(first["pressure_inward_pa"]+second["pressure_inward_pa"])
            self.assertLess(max(abs(first["inward_pressure_slope_pa_per_mm"]),
                                abs(second["inward_pressure_slope_pa_per_mm"])),.02)
            path=result["path"]
            cross=analyze_path([row["inward_center_mm"] for row in path],
                               [row["pressure_inward_pa"] for row in path],[target])
            self.assertEqual(len(cross["target_loads"][0]["crossings"]),3)
            self.assertLess(result["maximum_work_gap_over_maximum_energy"],2e-4)
        for coarse,fine in zip(*(result["folds_bracketed_by_sampled_tangents"] for result in levels)):
            self.assertLess(abs(coarse["pressure_inward_pa"] / fine["pressure_inward_pa"] - 1),.02)

    def test_requires_explicit_ordered_controls_and_unsigned_geometry(self):
        args=(190., 150., 2600., 3.2, 59500., .22)
        for depths in ([1.,2.],[0.,0.],[0.,2.,1.],[0.,float("inf")]):
            with self.assertRaisesRegex(ValueError,"starting at zero"):
                solve_panel(*args,depths)
        with self.assertRaisesRegex(ValueError,"Gauss points"):
            solve_panel(*args,[0.,1.],modes=3,quadrature=12)

    def test_deep_opening_and_closed_cylinder_are_rejected(self):
        for half_arc in (6., np.pi*20.):
            with self.subTest(half_arc=half_arc), self.assertRaisesRegex(ValueError, "half-opening"):
                solve_panel(half_arc, 25., 20., 1., 70000., .3, [0., .01], modes=2)

    def test_cli_refuses_to_overwrite_existing_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp=Path(tmp)
            config=tmp/"request.json"
            target=tmp/"result.json"
            config.write_text(json.dumps(dict(circumferential_half_arc_mm=190.,axial_half_span_mm=150.,
                radius_mm=2600.,thickness_mm=3.2,young_mpa=59500.,poisson=.22,
                inward_center_mm=[0.,.1,.2],modes=3)),encoding="utf-8")
            command=[sys.executable,"-B",str(SCRIPTS/"nonlinear_cylindrical_pressure.py"),
                     str(config),str(target)]
            subprocess.run(command,check=True)
            first=target.read_bytes()
            self.assertLess(json.loads(first)["path"][-1]["pressure_radial_pa"],0)
            repeated=subprocess.run(command,capture_output=True,check=False)
            self.assertNotEqual(repeated.returncode,0)
            self.assertEqual(target.read_bytes(),first)


if __name__=="__main__":
    unittest.main()
