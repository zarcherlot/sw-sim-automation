"""Check signed surface results, explicit component binding and finite kinematic fits."""
import hashlib
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from audit_tet10_jacobians import EDGES, MESH_HEADER, NODES_HEADER
from cylindrical_displacement import FIELD_HEADER, measure


class CylindricalDisplacementTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.request = self.folder / "request.json"
        self.axis = np.array([1., 0., 1.])/math.sqrt(2)
        self.radial = np.array([0., 1., 0.])
        self.tangent = np.cross(self.axis, self.radial)
        self.origin = np.array([4., -8., 2.])
        self.radius = 7.
        self.angle = .3
        self.height = 2.
        self.omega = .02*self.axis
        self.surface_selection = [1, 2, 3, 5, 6, 7]
        self.cells = [[1, *range(1, 11)], [2, *range(11, 21)]]
        coordinates = self.points()
        vectors = np.cross(self.omega, coordinates-self.origin)
        # Coincident geometry from a different, independently connected component has different displacements.
        vectors[10:] *= -3
        self.coordinates = coordinates
        self.vectors = vectors
        self._tables()

    def points(self):
        def position(theta, z):
            return (self.origin+self.radius*(math.cos(theta)*self.radial+math.sin(theta)*self.tangent)
                    + z*self.axis)
        parameters = [(0, 0), (self.angle, 0), (0, self.height)]
        corners = [position(*args) for args in parameters]
        corners.append(corners[0]+2*self.radial)
        mids = []
        for a, b in EDGES:
            if b == 3:
                mids.append((corners[a]+corners[b])/2)
            else:
                mids.append(position(*((np.array(parameters[a])+parameters[b])/2)))
        data = np.vstack(corners+mids)
        return np.vstack((data, data))

    def _table(self, name, header, array):
        dest = self.folder / f"{name}.csv"
        fmt = "%d" if name == "elements" else ["%d","%.17g","%.17g","%.17g"]
        with dest.open("w", encoding="utf-8", newline="") as stream:
            np.savetxt(stream, array, fmt=fmt, header=header, comments="", delimiter=",")
        return self._entry(dest)

    @staticmethod
    def _entry(path):
        return {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def _tables(self):
        ids = np.arange(1, 21)
        self.config = {
            "schema_version": 1,
            "nodes": self._table("nodes", NODES_HEADER, np.column_stack((ids,self.coordinates))),
            "elements": self._table("elements", MESH_HEADER, self.cells),
            "displacements": self._table("displacements",FIELD_HEADER,
                                          np.column_stack((ids,self.vectors))[::-1]),
            "axis_points_mm": [self.origin.tolist(), (self.origin+self.axis).tolist()],
            "faces": [{"item":"Connector","selection_index":1,"component":"A",
                       "radius_mm":self.radius,"radius_tolerance_mm":1e-8,
                       "cad_area_mm2": self.radius*self.angle*self.height/2, "area_relative_tolerance":.01}],
        }
        self.selection = {"nodes":20,"elements":2,"selection_node_sets":[
            {"item":"Connector","selection_index":1,"component":"A","ids":self.surface_selection+[1]},
            {"item":"Connector","selection_index":2,"component":"B","ids":[n+10 for n in self.surface_selection]},
        ]}

    def result(self):
        path = self.folder/"selection.json"
        path.write_text(json.dumps(self.selection),encoding="utf-8")
        self.config["selection_sets"] = self._entry(path)
        self.request.write_text(json.dumps(self.config),encoding="utf-8")
        return measure(self.request)["faces"][0]

    def test_tilted_axis_projection_uses_only_bound_ids_and_preserves_sign(self):
        direct = self.result()
        self.config["axis_points_mm"].reverse()
        reverse = self.result()
        self.assertEqual(direct["nodes"],6)
        self.assertEqual(direct["exterior_triangles"],1)
        self.assertAlmostEqual(direct["tangential_node_arithmetic_mean_mm"],.14,places=12)
        self.assertAlmostEqual(direct["tangential_area_weighted_mean_mm"],.14,places=4)
        self.assertNotAlmostEqual(direct["global_node_arithmetic_mean_xyz_mm"][1],.14,places=4)
        for key in ("tangential_node_arithmetic_mean_mm","tangential_area_weighted_mean_mm"):
            self.assertAlmostEqual(reverse[key],-direct[key],places=12)
        self.config["faces"][0].update(selection_index=2,component="B")
        second = self.result()
        self.assertAlmostEqual(second["tangential_node_arithmetic_mean_mm"],.42,places=12)

    def test_rotation_fit_recovers_transverse_components_and_is_invariant_to_translation(self):
        self.omega = np.array([-.02, .006, .013])
        self.vectors = np.cross(self.omega,self.coordinates-self.origin) + [3,-2,5]
        self._tables()
        fit = self.result()["rigid_motion_fit"]
        np.testing.assert_allclose(fit["rotation_xyz_rad"],self.omega,atol=1e-13)
        self.assertAlmostEqual(fit["rotation_about_axis_rad"],float(self.omega @ self.axis),places=13)
        self.assertLess(fit["displacement_fit_rms_mm"],1e-13)

    def test_surface_binding_and_coverage_reject_incomplete_or_wrong_faces(self):
        self.config["faces"][0]["component"] = "wrong"
        with self.assertRaisesRegex(ValueError,"one CAD-bound"):
            self.result()
        self.config["faces"][0]["component"] = "A"
        self.selection["selection_node_sets"][0]["ids"] = [1,2,3,5,6]
        with self.assertRaisesRegex(ValueError,"not covered"):
            self.result()
        self.selection["selection_node_sets"][0]["ids"] = self.surface_selection
        self.config["faces"][0]["radius_mm"] *= 2
        with self.assertRaisesRegex(ValueError,"radii differ"):
            self.result()
        self.config["faces"][0]["radius_mm"] = self.radius
        self.config["faces"][0]["cad_area_mm2"] *= 2
        with self.assertRaisesRegex(ValueError,"area differs"):
            self.result()

    def test_modified_field_cannot_be_used_with_pinned_request(self):
        self.result()
        with (self.folder/"displacements.csv").open("a",encoding="utf-8") as stream:
            stream.write("\n")
        with self.assertRaisesRegex(ValueError,"SHA-256 differs"):
            self.result()


if __name__ == "__main__":
    unittest.main()
