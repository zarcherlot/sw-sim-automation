"""Check signed truss forces, redundant-member compatibility and mechanisms."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/truss_static.py"
spec = spec_from_file_location("truss_static", SCRIPT)
truss = module_from_spec(spec)
spec.loader.exec_module(truss)


def member(i, j, area=1e-4):
    return dict(ends=[i, j], young_pa=2e11, area_m2=area)


def bar():
    return dict(schema_version=1, joints_m={"left": [0, 0, 0], "right": [2, 0, 0]},
                members={"bar": member("left", "right")}, forces_N={"right": [100, 0, 0]},
                fixed_translations={"left": [True, True, True], "right": [False, True, True]})


class TrussStatic(unittest.TestCase):
    def test_compression_and_tension_are_invariant_under_endpoint_reversal(self):
        for force in (-100, 100):
            for ends in (("left", "right"), ("right", "left")):
                with self.subTest(force=force, ends=ends):
                    request = bar()
                    request["members"]["bar"] = member(*ends)
                    request["forces_N"]["right"][0] = force
                    result = truss.solve(request)
                    solution = result["independent"]
                    self.assertEqual(result["status"], "solved")
                    self.assertAlmostEqual(solution["member_axial_force_N"]["bar"], force)
                    self.assertAlmostEqual(solution["reaction_N"]["left"][0], -force)
                    self.assertLess(solution["joint_equilibrium_residual_squared_N2"], 1e-22)

    def test_redundant_members_share_load_by_stiffness(self):
        request = bar()
        request["members"]["parallel"] = member("right", "left", area=2e-4)
        result = truss.solve(request)
        self.assertEqual(result["self_stress_count"], 1)
        force = result["independent"]["member_axial_force_N"]
        self.assertAlmostEqual(force["bar"], 100 / 3)
        self.assertAlmostEqual(force["parallel"], 200 / 3)

    def test_collinear_subdivision_has_transverse_mechanisms_but_preserves_axial_force(self):
        request = bar()
        request["joints_m"]["middle"] = [0.75, 0, 0]
        request["members"] = {"first": member("left", "middle"), "second": member("middle", "right")}
        result = truss.solve(request)
        self.assertEqual(result["status"], "solved_in_effective_space")
        self.assertEqual(result["mechanism_count"], 2)
        self.assertEqual(result["effective_rank"], 2)
        for force in result["independent"]["member_axial_force_N"].values():
            self.assertAlmostEqual(force, 100)

        request["forces_N"]["middle"] = [0, 1, 0]
        result = truss.solve(request)
        self.assertEqual(result["status"], "loaded_mechanism")
        self.assertNotIn("independent", result)
        self.assertAlmostEqual(result["load_outside_effective_space_squared_N2"], 1)

    def test_native_projection_reports_field_residual_and_preserves_compression(self):
        request = bar()
        request["forces_N"]["right"][0] = -100
        request["cwr_fields"] = dict(displacements_m={"left": [0, 0, 0], "right": [-1e-5, 0, 0]},
            reactions_N={"left": [100, 0, 0], "right": [0, 0, 0]},
            reaction_moments_Nm={"left": [0, 0, 0], "right": [0, 0, 0]})
        native = truss.solve(request)["native_cwr_projection"]
        self.assertAlmostEqual(native["member_axial_force_N"]["bar"], -100)
        self.assertAlmostEqual(native["force_difference_from_independent_N"]["bar"], 0)
        self.assertLess(native["joint_equilibrium_residual_squared_N2"], 1e-22)
        self.assertEqual(native["moment_closure_Nm"], [0, 0, 0])
        del request["cwr_fields"]["displacements_m"]["right"]
        with self.assertRaisesRegex(ValueError, "at every joint"):
            truss.solve(request)


if __name__ == "__main__":
    unittest.main()
