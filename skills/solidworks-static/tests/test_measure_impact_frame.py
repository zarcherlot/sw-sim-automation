"""Projected measurements on an independently defined, oblique transient field."""
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from measure_impact_frame import measure


class ImpactFrameTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "transient.npz"
        self.event = 1e-3
        self.elapsed_ms = 0.031
        self.axis = (3.0, 4.0, 0.0)
        self.ends = (17, 5)
        points = np.array([[0., 0., 0.], [10., 0., 0.], [3., 1., 0.],
                           [6., 0., 0.], [11., 0., 0.]])
        displacement = np.array([[1., 0., 0.], [-1., -2., 0.], [-3., -4., 0.],
                                 [-3., -4., 0.], [0., 1., 20.]])
        np.savez(self.path, time_s=[self.event, self.event + 31e-6, self.event + 45e-6],
                 nodes_id=[17, 5, 23, 9, 12], xyz0_mm=points,
                 u_mm=[np.zeros_like(points), displacement, displacement * 2])
        self.checksum = hashlib.sha256(self.path.read_bytes()).hexdigest()

    def read(self, **kwargs):
        return measure(self.path, self.checksum, self.event, self.elapsed_ms, [17, 5], **kwargs)

    def test_existing_resultant_and_probe_contract(self):
        legacy = self.read()
        self.assertNotIn("axial_projection", legacy)
        self.assertEqual(legacy["source_frame_index_zero_based"], 1)
        self.assertEqual(legacy["whole_nodal_resultant_mm"]["maximum"]["node_id"], 12)
        self.assertEqual([row["node_id"] for row in legacy["probe_nodes"]], [17, 5])

    def test_signed_projection_span_and_two_probe_separation_are_distinct(self):
        report = self.read(axis=self.axis, end_nodes=self.ends)
        projected = report["axial_projection"]
        np.testing.assert_allclose(projected["axis_unit_vector"], [0.6, 0.8, 0.0])
        extreme = projected["whole_nodal_displacement_mm"]
        self.assertEqual(extreme["minimum"]["node_id"], 9)
        self.assertEqual(extreme["minimum"]["nodes_at_same_value"], 2)
        self.assertAlmostEqual(extreme["minimum"]["signed_displacement_axis_mm"], -5.0)
        self.assertAlmostEqual(extreme["maximum"]["signed_displacement_axis_mm"], 0.8)
        self.assertAlmostEqual(extreme["maximum_magnitude"]["magnitude_mm"], 5.0)
        self.assertEqual(projected["whole_nodal_deformed_coordinates_mm"]["minimum"]["node_id"], 23)
        self.assertAlmostEqual(projected["whole_nodal_deformed_coordinates_mm"]["span_mm"], 9.8)
        pair = projected["end_pair"]
        self.assertAlmostEqual(pair["reference_separation_mm"], 6.0)
        self.assertAlmostEqual(pair["relative_displacement_mm"], -2.8)
        self.assertAlmostEqual(pair["deformed_separation_mm"], 3.2)

    def test_axis_reversal_and_explicit_probe_order(self):
        direction = tuple(-component for component in self.axis)
        projected = self.read(axis=direction, end_nodes=self.ends[::-1])["axial_projection"]
        self.assertAlmostEqual(projected["whole_nodal_displacement_mm"]["maximum"]["signed_displacement_axis_mm"], 5.0)
        self.assertAlmostEqual(projected["end_pair"]["relative_displacement_mm"], -2.8)
        large = self.read(axis=(1.2e308, 1.6e308, 0.0))["axial_projection"]
        np.testing.assert_allclose(large["axis_unit_vector"], [0.6, 0.8, 0.0])

    def test_invalid_probe_order_and_axis(self):
        with self.assertRaisesRegex(ValueError, "requires --axis"):
            self.read(end_nodes=self.ends)
        with self.assertRaisesRegex(ValueError, "nonzero"):
            self.read(axis=(0., 0., 0.))
        with self.assertRaisesRegex(ValueError, "ordered"):
            self.read(axis=self.axis, end_nodes=self.ends[::-1])
        with self.assertRaisesRegex(ValueError, "distinct existing"):
            self.read(axis=self.axis, end_nodes=(17, 170))

    def test_requested_frame_must_exist(self):
        with self.assertRaisesRegex(ValueError, "No stored frame at physical time"):
            measure(self.path, self.checksum, self.event, 0.035, [], axis=self.axis)


if __name__ == "__main__":
    unittest.main()
