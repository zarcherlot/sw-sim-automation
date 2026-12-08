import csv
import tempfile
from pathlib import Path
import sys
import unittest

import numpy as np


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from inplane_shell_evidence import audit


class InplaneShellEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.base = Path(self.scratch.name)
        self.ids = [10, 20, 30, 40, 50, 60, 70, 80, 90]
        self.xy = np.array([[0, 0], [1, 0], [1, 1], [0, 1], [.5, 0], [1, .5], [.5, 1], [0, .5], [.5, .5]])
        self.origin = np.array([2, 3, 4])
        self.axes = np.array([[.6, .8, 0], [0, 0, 1]])
        self.xyz = self.origin + self.xy @ self.axes
        self.write("nodes.csv", ["id", "x_m", "y_m", "z_m"], zip(self.ids, *self.xyz.T))
        self.write("elements.csv", ["id", *[f"n{i}" for i in range(1, 7)]],
                   [[1, 10, 30, 20, 50, 90, 60], [2, 10, 30, 40, 70, 80, 90]])

    def write(self, name, header, rows):
        with (self.base/name).open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows(rows)

    def segment(self, i, j):
        return self.xyz[[i, j]].tolist()

    def inputs(self, u):
        self.write("u.csv", ["id", "ux", "uy", "uz"], zip(self.ids, *(u @ self.axes).T))
        return {
            "plane": {"origin_m": self.origin.tolist(), "axis_u": self.axes[0].tolist(), "axis_v": self.axes[1].tolist(),
                      "geometry_tolerance_m": 1e-8},
            "thickness_m": .5, "time_s": 10, "displacement_tolerance_m": 1e-9,
            "nodes": {"path": "nodes.csv"}, "elements": {"path": "elements.csv"},
            "displacements": {"path": "u.csv", "frame": "global", "components": ["ux", "uy", "uz"], "scale_to_si": 1},
            "fixed_edges_m": [self.segment(0, 3)],
            "probes": {"free": {"segments_m": [self.segment(1, 2)], "component_global": self.axes[1].tolist(),
                                "point_m": (self.origin + np.array([1, .25]) @ self.axes).tolist()}},
        }

    @staticmethod
    def reaction_spec(convention):
        return {"path": "rf.csv", "frame": "plane", "components": ["ru", "rv"], "scale_to_si": 1,
                "convention": convention, "id_column": "node"}

    def test_dual_edge_dead_pressure_and_quadratic_probe_in_rotated_plane(self):
        x, y = self.xy.T
        request = self.inputs(np.column_stack((np.zeros_like(x), x*y*(1.2-y))))
        request["pressure_groups"] = [{"name": "paired edges", "segments_m": [self.segment(0, 1), self.segment(3, 2)],
                                       "reference_pressure_pa": -2, "time_multiplier": [[0, 0], [10, 5]],
                                       "direction_global": self.axes[1].tolist()}]
        # The raw RF sum contains -5/6 N from each loaded corner at the clamp.
        self.write("rf.csv", ["node", "ru", "rv"], [(10, 0, 5-5/6), (40, 0, 5-5/6), (80, 0, 0)])
        request["reactions"] = self.reaction_spec("includes_applied")
        result = audit(request, self.base)
        np.testing.assert_allclose(result["loads"][0]["resultant_global_N"], [0, 0, -10], atol=1e-12)
        np.testing.assert_allclose(result["reaction_readback"]["subtracted_support_load_global_N"], [0, 0, -5/3])
        np.testing.assert_allclose(result["reaction_readback"]["force_residual_global_N"], 0, atol=1e-12)
        probe = result["probes"]["free"]
        np.testing.assert_allclose(probe["nodal_range_m"], [0, .35], atol=1e-12)
        np.testing.assert_allclose(probe["quadratic_range_m"], [0, .36], atol=1e-12)
        self.assertAlmostEqual(probe["point"]["value_m"], .2375)
        self.assertAlmostEqual(probe["reference_length_mean_m"], 4/15)

    def test_affine_biot_solution_and_force_moment_balance(self):
        x, y = self.xy.T
        request = self.inputs(np.column_stack((.02*x, np.zeros_like(y))))
        request["pressure_groups"] = [{"name": "traction on end", "segments_m": [self.segment(1, 2)],
                                       "reference_pressure_pa": 20, "time_multiplier": [[0, 0], [10, 1]],
                                       "direction_global": self.axes[0].tolist()}]
        self.write("rf.csv", ["node", "ru", "rv"], [(10, -10/6, 0), (40, -10/6, 0), (80, -40/6, 0)])
        request["reactions"] = self.reaction_spec("support_reaction")
        request["biot_material"] = {"young_pa": 1000, "poisson": 0}
        result = audit(request, self.base)
        np.testing.assert_allclose(result["reaction_readback"]["moment_residual_global_Nm"], 0, atol=1e-12)
        field = result["biot_field"]
        self.assertAlmostEqual(field["strain_energy_J"], .1, places=11)
        self.assertAlmostEqual(field["area_ratio_min"], 1.02)
        self.assertLess(field["max_free_residual_N"], 1e-11)
        self.assertLess(field["max_difference_from_read_support_reaction_N"], 1e-11)

    def test_rejects_unbound_segments_curves_and_off_mid_side(self):
        request = self.inputs(np.zeros_like(self.xy))
        request["pressure_groups"] = [{"name": "unbound diagonal", "segments_m": [self.segment(0, 2)],
                                       "reference_pressure_pa": -2, "time_multiplier": [[0, 0], [10, 5]],
                                       "direction_global": self.axes[1].tolist()}]
        with self.assertRaisesRegex(ValueError, "complete exterior mesh chain"):
            audit(request, self.base)
        request["pressure_groups"][0]["segments_m"] = [self.segment(0, 1)]
        request["time_s"] = 11
        with self.assertRaisesRegex(ValueError, "without extrapolation"):
            audit(request, self.base)
        self.xyz[-1] += .03 * self.axes[0]
        self.write("nodes.csv", ["id", "x_m", "y_m", "z_m"], zip(self.ids, *self.xyz.T))
        with self.assertRaisesRegex(ValueError, "straight and centered"):
            audit(request, self.base)


if __name__ == "__main__":
    unittest.main()
