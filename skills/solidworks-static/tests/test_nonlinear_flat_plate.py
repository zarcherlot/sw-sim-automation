import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from nonlinear_flat_plate import RectangularPlate, solve_curve


class FlatPlateTests(unittest.TestCase):
    def test_rectangular_navier_limit_and_axis_exchange(self):
        args = dict(h_mm=2.5, e_mpa=71000.0, nu=0.24, pressure_mpa=[1e-7], inplane_boundary="locked", modes=8)
        xy = solve_curve(400.0, 200.0, **args)
        yx = solve_curve(200.0, 400.0, **args)
        last = xy["history"][-1]
        theory = last["p_Lx4_over_D_h"] * xy["linear_check"]["navier_compliance"]
        self.assertLess(abs(last["w_center_over_h"] / theory - 1), 1e-5)
        self.assertAlmostEqual(last["w_center_mm"], yx["history"][-1]["w_center_mm"], places=11)

    def test_clamped_trial_meets_both_edge_conditions_and_linear_energy(self):
        args = dict(a_mm=600.0, b_mm=350.0, h_mm=2.5, e_mpa=71000.0, nu=0.24, pressure_mpa=[1e-8],
                    inplane_boundary="locked", transverse_boundary="clamped", modes=1)
        solution = solve_curve(**args)
        r = args["a_mm"] / args["b_mm"]
        # Exact integrals of f, f², (f')² and (f'')² for f(x)=(1-x²)² on [0,1].
        f, f2, df2, ddf2 = 8/15, 128/315, 128/105, 64/5
        single_mode_compliance = f**2 / ((1 + r**4) * f2 * ddf2 + 2 * r**2 * df2**2)
        last = solution["history"][-1]
        self.assertAlmostEqual(solution["linear_check"]["ritz_compliance"], single_mode_compliance, places=13)
        self.assertIsNone(solution["linear_check"]["navier_compliance"])
        self.assertLess(abs(last["w_center_over_h"] / (single_mode_compliance * last["p_Lx4_over_D_h"]) - 1), 1e-8)
        for edge in solution["last_load_physical_edges"].values():
            self.assertLess(edge["max_abs_transverse_over_h"], 1e-14)
            self.assertLess(edge["max_abs_transverse_normal_slope"], 1e-14)
            self.assertLess(max(edge["max_abs_inplane_displacement_mm"]), 1e-14)
        with self.assertRaisesRegex(ValueError, "Clamped quartic membrane energy"):
            solve_curve(**args, quadrature=8)

    def test_membrane_boundary_and_energy(self):
        a, h, young = 600.0, 3.0, 70000.0
        # Same dead pressure and bending support with four different membrane constraints.
        p = 278.5 * young * (h/a)**4
        responses = {}
        for boundary in ("locked", "normal_fixed", "straight_free", "released"):
            solution = solve_curve(a, a, h, young, np.sqrt(0.1), np.linspace(0, p, 7), boundary, modes=8)
            out = solution["history"][-1]
            edge = solution["last_load_physical_edges"]["right_x_positive"]
            self.assertLess(out["relative_equilibrium_residual"], 1e-9)
            self.assertLess(out["relative_energy_identity_residual"], 1e-9)
            self.assertLess(edge["max_abs_transverse_over_h"], 1e-12)
            if boundary == "released":
                self.assertGreater(edge["normal_inplane_displacement_span_mm"], 0.1)
            else:
                self.assertLess(edge["normal_inplane_displacement_span_mm"], 1e-12)
            if boundary == "normal_fixed":
                self.assertLess(abs(edge["edge_midpoint_inplane_mm"][0]), 1e-12)
                self.assertGreater(abs(edge["edge_midpoint_inplane_mm"][1]), 1e-5)
            if boundary == "straight_free":
                self.assertGreater(abs(edge["edge_midpoint_inplane_mm"][0]), 0.05)
            responses[boundary] = out["abs_w_center_over_h"]
        # TN 846 Fig. 11 and Table XI bracket the normal-fixed theoretical value
        # at this nondimensional load. This is a theory-truncation cross-check.
        self.assertGreaterEqual(responses["normal_fixed"], 1.827)
        self.assertLessEqual(responses["normal_fixed"], 1.846)
        self.assertLess(responses["locked"], responses["normal_fixed"])
        self.assertLess(responses["normal_fixed"], responses["straight_free"])
        self.assertLess(responses["straight_free"], responses["released"])

    def test_condensed_tangent_is_the_derivative_of_the_residual(self):
        plate = RectangularPlate(4, 32, 0.27, 1.4, "straight_free")
        w = np.linspace(-0.02, 0.15, 16)
        direction = np.cos(np.arange(16))
        q = 18.0
        tangent = plate.state(w, q, tangent=True)[3]
        eps = 1e-6
        fd = (plate.state(w+eps*direction, q)[0] - plate.state(w-eps*direction, q)[0]) / (2*eps)
        np.testing.assert_allclose(tangent @ direction, fd, rtol=1e-8, atol=1e-8)

    def test_cli_sign_and_consistent_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            opts = dict(a_mm=302.0, b_mm=215.0, h_mm=2.4, e_mpa=71000.0, nu=0.22, pressure_mpa=[0, 0.018],
                        inplane_boundary="normal_fixed", modes=6, direction_z=-1)
            source, out = root / "plate.json", root / "result.json"
            source.write_text(json.dumps(opts), encoding="utf-8")
            subprocess.run([sys.executable, "-B", str(SCRIPTS / "nonlinear_flat_plate.py"), str(source), str(out)], check=True)
            negative = json.loads(out.read_text())["history"][-1]
            opts["direction_z"] = 1
            positive = solve_curve(**opts)["history"][-1]
            self.assertAlmostEqual(negative["w_center_over_h"], -positive["w_center_over_h"], places=13)
            self.assertAlmostEqual(negative["membrane_energy_Nmm"], positive["membrane_energy_Nmm"], places=13)
            self.assertGreater(positive["p_a4_over_E_h4"], 0)

    def test_absolute_pressure_and_paired_static_times(self):
        options = dict(a_mm=302.0, b_mm=215.0, h_mm=2.4, e_mpa=71000.0, nu=0.22,
                       inplane_boundary="locked", transverse_boundary="clamped", modes=4, direction_z=-1)
        result = solve_curve(**options, pressure_mpa=[0, .005, .02], time_s=[0, 5, 20])
        self.assertEqual([row["time_s"] for row in result["history"]], [0, 5, 20])
        self.assertEqual([row["pressure_global_z_mpa"] for row in result["history"]], [0, -.005, -.02])
        self.assertLess(result["history"][-1]["w_center_mm"], 0)
        for pressure, times in [([.005, .02], [5, 20]), ([0, .02], [20, 5]), ([0, .005, .02], [0, 20])]:
            with self.assertRaisesRegex(ValueError, "time_s requires"):
                solve_curve(**options, pressure_mpa=pressure, time_s=times)


if __name__ == "__main__":
    unittest.main()
