"""Regression tests for AgentFEM source-point coverage and scoring."""
from itertools import combinations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

try:
    import meshio
    import numpy as np
except ModuleNotFoundError:
    meshio = None
    np = None

if np is not None:
    if __package__:
        from .review_agentfem import PEAK, audit_source_fields, indexed_row, metric
    else:
        from review_agentfem import PEAK, audit_source_fields, indexed_row, metric


@unittest.skipUnless(meshio is not None, "AgentFEM field review requires NumPy and meshio")
class AgentFEMReviewTests(unittest.TestCase):
    @staticmethod
    def fields():
        # The first solid tetrahedral partition has an internal sampled point.
        points = np.array([
            (-4, 0, 0), (-2, 0, 0), (-4, 2, 0), (-4, 0, 189), (-2, 0, 189), (-4, 2, 189),
            (2, 0, 0), (3, 0, 0), (2, 1, 0), (2, 0, 189), (3, 0, 189), (2, 1, 189),
        ], dtype=float) / 1000
        outer = (0, 1, 2, 3)
        points = np.vstack([points, points[list(outer)].mean(axis=0)])
        center = 12
        tetra = [(*face, center) for face in combinations(outer, 3)]
        tetra += [(1, 2, 3, 4), (2, 3, 4, 5), (6, 7, 8, 9), (7, 8, 9, 10), (8, 9, 10, 11)]
        faces = [face for cell in tetra for face in combinations(sorted(cell), 3)]
        exterior = np.array(sorted({face for face in faces if faces.count(face) == 1}))
        edges = {edge for cell in tetra for edge in combinations(sorted(cell), 2)}
        dofs = 3 * (len(points) + len(edges))
        mesh = meshio.Mesh(points, [("tetra", np.array(tetra))])
        displacement = np.zeros_like(points)
        displacement[3:6, 2] = -0.0001
        displacement[9:12, 2] = -0.0002
        displacement[center] = [0.00024, 0, 0.00018]
        reversed_ids = np.arange(len(points) - 1, -1, -1)
        plan = {"support_z_mm": 0, "seat_z_mm": 189, "mesh_plane_tolerance_mm": 0.0002}
        return mesh, points[::-1], displacement[::-1], reversed_ids[exterior[:, ::-1]], {"dofs": dofs}, plan

    def test_reordered_raw_nodes_include_the_interior_peak_and_distinct_mean_conventions(self):
        source = audit_source_fields(*self.fields())
        self.assertEqual(source["exported_interior_nodes"], 1)
        self.assertFalse(source["peak"]["on_exterior"])
        self.assertAlmostEqual(source["peak"]["magnitude_mm"], 0.3)
        self.assertEqual(source["seat"]["nodes"], 6)
        self.assertAlmostEqual(source["seat"]["arithmetic_mean_mm"], 0.15)
        self.assertAlmostEqual(source["seat"]["linear_interpolant_area_mean_mm"], 0.12)
        self.assertEqual(source["fixed_sample_max_displacement_mm"], 0)

    def test_incomplete_exterior_evidence_cannot_pair_the_source(self):
        mesh, points, displacement, triangles, summary, plan = self.fields()
        with self.assertRaisesRegex(ValueError, "differ from the exterior"):
            audit_source_fields(mesh, points, displacement, triangles[:-1], summary, plan)

    def test_support_components_and_seat_projection_are_invariant_under_rigid_motion(self):
        mesh, points, displacement, triangles, summary, plan = self.fields()
        original = audit_source_fields(mesh,points,displacement,triangles,summary,plan)
        rotation = np.array([[.6,0,.8],[0,1,0],[-.8,0,.6]])
        offset_m = np.array([1.,2.,.3])
        normal = rotation[:,2]
        moved = meshio.Mesh(mesh.points @ rotation.T + offset_m,mesh.cells)
        transformed = dict(mesh_plane_tolerance_mm=plan["mesh_plane_tolerance_mm"],
                           support_plane=dict(outward_normal=(-normal).tolist(),point_mm=(1000*offset_m).tolist()),
                           seat_plane=dict(outward_normal=normal.tolist(),point_mm=(1000*offset_m+189*normal).tolist()))
        observed = audit_source_fields(moved,points @ rotation.T + offset_m,displacement @ rotation.T,
                                       triangles,summary,transformed)
        np.testing.assert_allclose([a["area_mm2"] for a in observed["support_faces"]],
                                   [a["area_mm2"] for a in original["support_faces"]],rtol=1e-10)
        self.assertAlmostEqual(observed["seat"]["linear_interpolant_area_mean_mm"],
                               original["seat"]["linear_interpolant_area_mean_mm"])

    def test_indeterminate_keeps_the_numeric_comparison(self):
        ref = {"value": 0.2, "kind": "displacement", "graded": True,
               "tol": {"kind": "rel", "value": .1}, "provenance": "publisher case summary"}
        definition = {"key": PEAK, "definition": "peak solid-node magnitude", "unit": "mm"}
        self.assertEqual(metric(.19, ref, definition, [])["numerical_status"], "met")
        self.assertEqual(metric(.17, ref, definition, [])["numerical_status"], "unmet")
        uncertain = metric(.19, ref, definition, ["A pressure assignment could not be paired."])
        self.assertEqual(uncertain["numerical_status"], "indeterminate")
        self.assertEqual(uncertain["value"], .19)
        self.assertEqual(uncertain["reference_value"], .2)
        self.assertAlmostEqual(uncertain["relative_error"], .05)

    def test_reference_index_matches_only_the_complete_task_id(self):
        with TemporaryDirectory() as folder:
            index = Path(folder) / "references.jsonl"
            case = "A-AGENTFEM-fresh_test_001"
            live = {"task_id": case}
            index.write_text('{"task_id":"' + case + '0","references":INVALID}\n'
                             + json.dumps(live) + "\n", encoding="utf-8")
            self.assertEqual(indexed_row(index, case), live)


if __name__ == "__main__":
    unittest.main()
