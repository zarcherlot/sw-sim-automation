"""Regress signed stress projection and 3-D node binding on native-style CSV files."""

import csv
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from cylindrical_stress_probes import COMPONENTS, COORDINATES, evaluate


class CylindricalStressProbes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def request(self, rows, axis, probes, unit="MPa"):
        field = self.folder / "field.csv"
        with field.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("node", *COORDINATES, *COMPONENTS))
            writer.writerows(rows)
        request = self.folder / "request.json"
        recovery = {"step": 1, "midside_averaging": False}
        request.write_text(json.dumps({
            "stress_csv": {"path": field.name, "sha256": hashlib.sha256(field.read_bytes()).hexdigest(),
                           "recovery": recovery},
            "axis_points_m": axis, "axis_tolerance_m": 1e-9, "unit": unit, "probes": probes,
        }), encoding="utf-8")
        return request

    def test_tilted_translated_axis_signed_stress_and_reversal(self):
        axis = [[1, 2, 3], [1, 3, 4]]
        row = [11, 4, 2.2, 3.2, -3, 4, 2, 7, 8, 5]
        probe = {"key": "oblique", "target_xyz_m": [4, 2.2, 3.2], "max_distance_m": 1e-8}
        direct = evaluate(self.request([row], axis, [probe]))
        reversed_ = evaluate(self.request([row], axis[::-1], [probe]))
        for result in (direct, reversed_):
            point = result["probes"][0]
            self.assertEqual(point["actual_xyz_m"], (4, 2.2, 3.2))
            self.assertAlmostEqual(point["radius_m"], 3.)
            self.assertAlmostEqual(point["radial_stress"], -3.)
            self.assertAlmostEqual(point["tangential_stress"], -2.)
        a = direct["probes"][0]["tangential_direction_global"]
        b = reversed_["probes"][0]["tangential_direction_global"]
        for x, y in zip(a, b):
            self.assertAlmostEqual(x, -y)
        self.assertEqual(direct["source"]["field_recovery_as_supplied"]["midside_averaging"], False)

    def test_same_x_and_radius_on_different_layers_preserves_selected_node(self):
        rows = [[1, 1, 1, 0, 6, 4, 1, 2, 0, 0], [2, 1, 1, 1, -6, -4, -1, -2, 0, 0]]
        probe = {"key": "upper", "target_xyz_m": [1, 1, 1], "max_distance_m": .05}
        result = evaluate(self.request(rows, [[0, 0, 0], [0, 0, 1]], [probe], "psi"))
        point = result["probes"][0]
        self.assertEqual(point["node_id"], 2)
        self.assertEqual(point["axial_coordinate_m"], 1.)
        self.assertAlmostEqual(point["radial_stress"], -7e6/6894.757293168361)
        self.assertAlmostEqual(point["tangential_stress"], -3e6/6894.757293168361)

    def test_concident_nodes_need_an_independently_bound_id(self):
        rows = [[1, 1, 0, 0, 1, 2, 3, 0, 0, 0], [2, 1, 0, 0, 4, 5, 6, 0, 0, 0]]
        axis = [[0, 0, 0], [0, 0, 1]]
        probe = {"key": "surface", "target_xyz_m": [1, 0, 0], "max_distance_m": .01}
        with self.assertRaisesRegex(ValueError, "multiple nodes"):
            evaluate(self.request(rows, axis, [probe]))
        bound = evaluate(self.request(rows, axis, [{**probe, "node_id": 2}]))["probes"][0]
        self.assertEqual(bound["node_id"], 2)
        self.assertAlmostEqual(bound["radial_stress"], 4.)
        with self.assertRaisesRegex(ValueError, "outside the 3-D"):
            evaluate(self.request(rows, axis, [{**probe, "node_id": 2, "target_xyz_m": [1, 0, 1]}]))

    def test_reports_missing_location_and_rejects_an_axial_probe_or_changed_field(self):
        row = [1, 0, 0, 3, 4, 5, 6, 0, 0, 0]
        axis = [[0, 0, 0], [0, 0, 1]]
        probe = {"key": "center", "target_xyz_m": [0, 0, 3], "max_distance_m": 1e-6}
        request = self.request([row], axis, [probe])
        with self.assertRaisesRegex(ValueError, "undefined on the axis"):
            evaluate(request)
        missing = self.request([row], axis, [{**probe, "target_xyz_m": [.1, 0, 3]}])
        with self.assertRaisesRegex(ValueError, "no node"):
            evaluate(missing)
        with (self.folder / "field.csv").open("a", encoding="utf-8") as stream:
            stream.write("\n")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            evaluate(missing)


if __name__ == "__main__":
    unittest.main()
