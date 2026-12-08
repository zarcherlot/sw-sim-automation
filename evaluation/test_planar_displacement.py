"""Regression tests for signed displacement and rotation on exterior Tet10 planes."""
import csv
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


_script = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/planar_displacement.py"
_spec = spec_from_file_location("planar_displacement", _script)
planar = module_from_spec(_spec)
_spec.loader.exec_module(planar)


class PlanarDisplacementTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.points = [
            (5, 0, 0), (5, 2, 0), (5, 0, 2), (7, 0, 0),
            (5, 1, 1), (6, 1, 0), (5, 0, 1), (5, 1, 0), (6, 0, 1), (6, 0, 0),
        ]
        self.nodes = tuple(range(1, 11))
        self.rows = [(i, *p) for i, p in zip(self.nodes, self.points)]
        self.translations = [(i, 0, -y**2, 0) for i, (_, y, _) in zip(self.nodes, self.points)]
        self.elements = [(11, *self.nodes)]
        self.write_tables()

    def table(self, name, header, rows):
        with (self.folder / name).open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows(rows)

    def write_tables(self):
        self.table("nodes.csv", ("id", "x_mm", "y_mm", "z_mm"), self.rows)
        self.table("displacements.csv", ("id", "ux_mm", "uy_mm", "uz_mm"), reversed(self.translations))
        self.table("tet10.csv", ("id", *(f"n{i}" for i in self.nodes)), self.elements)
        files = [{"path": name, "sha256": hashlib.sha256((self.folder / name).read_bytes()).hexdigest()}
                 for name in ("nodes.csv", "displacements.csv", "tet10.csv")]
        receipt = {"schema": "native-solid-displacement-mesh/1", "static_step": 1, "nodes": len(self.rows),
                   "elements": len(self.elements), "files": files}
        (self.folder / "displacement-mesh.json").write_text(json.dumps(receipt), encoding="utf-8")

    def measure(self, component="-uy", fit_rotation=False):
        return planar.calculate_mean(self.folder, plane_axis="x", at_mm=5, component=component,
                                     tolerance_mm=1e-7, cad_area_mm2=2, fit_rotation=fit_rotation)

    def test_quadratic_integral_differs_from_nodal_arithmetic_on_an_x_plane(self):
        measurement = self.measure()
        self.assertEqual(measurement["surface_nodes"], 6)
        self.assertEqual(measurement["surface_triangles"], 1)
        self.assertAlmostEqual(measurement["mesh_area_mm2"], 2)
        self.assertAlmostEqual(measurement["integral_displacement_mm3"], 4 / 3)
        self.assertAlmostEqual(measurement["area_weighted_mean_mm"], 2 / 3)
        self.assertEqual(measurement["node_arithmetic_mean_mm"], 1)
        self.assertAlmostEqual(self.measure("uy")["area_weighted_mean_mm"], -2 / 3)
        self.assertNotIn("section_rotation", measurement)

    def test_normal_displacement_fit_on_an_x_plane_preserves_rotation_sign(self):
        self.translations = [(i, 3e-5 + 2e-4*y - 7e-4*z, -y**2, 0)
                             for i, _, y, z in self.rows]
        self.write_tables()
        measurement = self.measure(fit_rotation=True)
        fit = measurement["section_rotation"]
        angles = fit["small_rotation_xyz_rad"]
        self.assertIsNone(angles["x"])
        self.assertAlmostEqual(angles["y"], -7e-4, places=13)
        self.assertAlmostEqual(angles["z"], -2e-4, places=13)
        self.assertEqual(fit["centroid_xyz_mm"][0], 5)
        self.assertAlmostEqual(fit["centroid_xyz_mm"][1], 2 / 3)
        self.assertAlmostEqual(fit["centroid_xyz_mm"][2], 2 / 3)
        self.assertAlmostEqual(fit["normal_displacement_fit_rms_mm"], 0, places=13)
        self.assertAlmostEqual(measurement["area_weighted_mean_mm"], 2 / 3)

    def test_quadratic_normal_warping_uses_an_area_fit(self):
        self.translations = [(i, 1e-4*y**2, 0, 0) for i, _, y, _ in self.rows]
        self.write_tables()
        fit = self.measure(fit_rotation=True)["section_rotation"]
        self.assertAlmostEqual(fit["small_rotation_xyz_rad"]["z"], -1.6e-4, places=13)
        self.assertAlmostEqual(fit["small_rotation_xyz_rad"]["y"], 0, places=13)
        self.assertAlmostEqual(fit["normal_displacement_fit_rms_mm"], 1e-4*(4/75)**0.5, places=13)

    def test_rotation_requires_straight_quadratic_edges(self):
        self.rows[7] = (8, 5, 1.025, 0)
        self.write_tables()
        with self.assertRaisesRegex(ValueError, "requires straight quadratic edges"):
            self.measure(fit_rotation=True)
        self.assertAlmostEqual(self.measure()["mesh_area_mm2"], 2)

    def test_tampered_native_field_table_is_rejected(self):
        with (self.folder / "displacements.csv").open("a", encoding="utf-8") as stream:
            stream.write("99,1,1,1\n")
        with self.assertRaisesRegex(ValueError, "table changed"):
            self.measure()

    def test_a_shared_face_cannot_be_interpreted_as_an_exterior_plane(self):
        self.elements.append((12, *self.nodes))
        self.write_tables()
        with self.assertRaisesRegex(ValueError, "shared by solid elements"):
            self.measure()


if __name__ == "__main__":
    unittest.main()
