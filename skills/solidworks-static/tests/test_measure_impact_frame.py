"""Projected measurements on an independently defined, oblique transient field."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from measure_impact_frame import measure, pack_native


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

    def test_float32_clock_uses_its_recorded_encoding(self):
        with np.load(self.path) as archive:
            fields = dict(archive)
        fields["time_s"] = fields["time_s"].astype(np.float32)
        np.savez(self.path, **fields)
        self.checksum = hashlib.sha256(self.path.read_bytes()).hexdigest()
        reading = self.read(axis=self.axis, end_nodes=self.ends)
        self.assertEqual(reading["source_frame_index_zero_based"], 1)
        self.assertEqual(reading["clock"]["stored_time_dtype"], "float32")
        self.assertAlmostEqual(reading["axial_projection"]["end_pair"]["deformed_separation_mm"], 3.2)
        with self.assertRaisesRegex(ValueError, "No stored frame"):
            measure(self.path, self.checksum, self.event, .036, [], axis=self.axis)

    def test_pack_native_binds_mesh_clock_and_field_files(self):
        root = self.path.parent

        def pin(name, data):
            (root/name).write_bytes(data)
            return dict(path=name,sha256=hashlib.sha256(data).hexdigest())

        nodes = pin("nodes.csv",b"id,x_m,y_m,z_m\n17,0,0,0\n5,0.01,0,0\n7,0,0.01,0\n2,0,0,0.01\n")
        elements = pin("elements.csv",b"id,c1,c2,c3,c4\n1,17,5,7,2\n")
        frame = pin("step.csv",b"id,ux_mm,uy_mm,uz_mm\n5,-1,0,0\n7,0,0,0\n17,0,0,0\n2,0,0,0\n")
        definition = dict(schema_version=1,result_scope="reopened_nodal_displacements",
                          displacement=dict(clock="physical_seconds",frame="model_global",nodes=nodes,elements=elements,
                              mesh=dict(nodes=4,elements=1,element_width=5,nodes_sha256=nodes["sha256"],
                                        elements_sha256=elements["sha256"]),
                              frames=[dict(frame,step=1,time_s=self.event)]))
        receipt = pin("drop-study.json",json.dumps(definition).encode())
        destination=root/"native.npz"
        pack_native(root/receipt["path"],receipt["sha256"],destination)
        reading=measure(destination,hashlib.sha256(destination.read_bytes()).hexdigest(),self.event,0,[5])
        self.assertEqual(reading["whole_nodal_resultant_mm"]["maximum"]["node_id"],5)
        with np.load(destination) as result:
            np.testing.assert_array_equal(result["xyz0_mm"][result["nodes_id"]==5],[[10,0,0]])
        (root/"step.csv").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"[Ff]ingerprint|SHA-256"):
            pack_native(root/receipt["path"],receipt["sha256"],root/"changed.npz")

    def test_requested_frame_must_exist(self):
        with self.assertRaisesRegex(ValueError, "No stored frame at physical time"):
            measure(self.path, self.checksum, self.event, 0.035, [], axis=self.axis)


if __name__ == "__main__":
    unittest.main()
