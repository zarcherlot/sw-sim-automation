"""Regression tests for the GeoPINONet published-field comparison."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .review_geopino import COLUMNS, FAMILY, audit_csv, compare_study, reference_row
else:
    from review_geopino import COLUMNS, FAMILY, audit_csv, compare_study, reference_row


class GeoPINONetReview(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.fixed = {"centroid_mm": [0, -10, 5], "area_mm2": 1000}
        self.loaded = {"centroid_mm": [0, 10, 5], "area_mm2": 1000}

    def test_reference_index_matches_the_complete_case_id(self):
        path = self.folder / "references.jsonl"
        expected = {"task_id": "A-GEOPINO-PLATE-1", "family": FAMILY, "status": "active", "grader": "numeric"}
        path.write_text('{"task_id":"A-GEOPINO-PLATE-10","references":INVALID}\n' + json.dumps(expected) + "\n",
                        encoding="utf-8")
        self.assertEqual(reference_row(path, "A-GEOPINO-PLATE-1"), expected)

    def test_csv_audit_keeps_cases_and_peak_positions_distinct(self):
        cases = (
            ("compression", (0, -3e-6, 4e-6), (0, -3e-6, -3.9e-6), -1e6, 0, [0, -1000, 0]),
            ("lateral", (4e-6, 3e-6, 0), (4e-6, -2.9e-6, 0), 0, 1e6, [1000, 0, 0]),
        )
        for name, peak, opposite, syy, sxy, force in cases:
            with self.subTest(study=name):
                path = self.folder / f"{name}.csv"
                with path.open("w", encoding="utf-8", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(COLUMNS)
                    writer.writerow([-0.05, -0.01, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
                    writer.writerow([0.05, 0.01, 0.01, *peak, 0, syy, 0, sxy, 0, 0])
                    writer.writerow([0.05, 0.01, 0, *opposite, 0, syy, 0, sxy, 0, 0])
                native = {"size_mm": 1, "peak_xyz_m": [0.05, 0.01, 0], "max_displacement_mm": 0.0048}
                audit = audit_csv(path, self.fixed, self.loaded, [native])
                self.assertEqual(audit["bbox_mm"], [-50, -10, 0, 50, 10, 10])
                self.assertEqual(audit["fixed_end_max_displacement_mm"], 0)
                self.assertEqual(audit["loaded_end_force_proxy_N"], force)
                self.assertAlmostEqual(audit["peak"]["magnitude_mm"], 0.005)
                paired = audit["peak_comparison_by_mesh"][0]
                self.assertEqual(paired["source_points_within_coordinate_tolerance"], 1)
                self.assertEqual(paired["distance_to_source_global_peak_mm"], 10)
                self.assertAlmostEqual(
                    paired["solidworks_minus_source_at_same_point_mm"] + paired["source_same_point_minus_source_global_peak_mm"],
                    native["max_displacement_mm"] - audit["peak"]["magnitude_mm"],
                )

    def test_within_provisional_tolerance_does_not_complete_source_pairing(self):
        force = [0, -1000, 0]
        material = {"name": "Structural Steel", "young_pa": 200e9, "poisson": 0.3}
        bbox = [-50, -10, 0, 50, 10, 10]
        plan = {"source_complexity": {"cad_bbox_mm": bbox}, "material": material,
                "fixed_displacement_abs_limit_mm": 1e-10}
        ref = {"kind": "displacement", "ref_class": "published_raw_field", "graded": True,
               "value": 0.005, "tol": {"kind": "rel", "value": 0.05}}
        source = {"rows": 3, "bbox_mm": bbox, "peak": {"magnitude_mm": 0.005},
                  "fixed_end_max_displacement_mm": 0, "loaded_end_mean_displacement_xyz_mm": [0, -0.004, 0]}
        native = {"levels": [{"max_displacement_mm": 0.0049}], "material": material, "physical_checks_passed": True,
                  "fixed_face_y_mm": -10, "loaded_face_y_mm": 10, "restraint_type": "swsRestraintTypeFixed",
                  "applied_force_N": force, "uniform_face_force": True}
        result = compare_study(ref, source, {"rows": 3}, native, plan, self.fixed, self.loaded, force, True)
        self.assertTrue(result["within_published_relative_tolerance"])
        self.assertAlmostEqual(result["relative_error"], 0.02)
        self.assertAlmostEqual(result["signed_difference_mm"], -0.0001)
        self.assertEqual(result["numerical_status"], "indeterminate")
        self.assertEqual(len(result["pairing_issues"]), 3)
        source["loaded_end_mean_displacement_xyz_mm"] = [0, 0.004, 0]
        result = compare_study(ref, source, {"rows": 3}, native, plan, self.fixed, self.loaded, force, False)
        self.assertEqual(result["numerical_status"], "indeterminate")
        self.assertTrue(any("force direction" in issue for issue in result["pairing_issues"]))
        self.assertTrue(any("physical or mesh checks" in issue for issue in result["pairing_issues"]))

    def test_oblique_plane_uses_the_full_stress_tensor_for_traction(self):
        path = self.folder / "oblique.csv"
        fixed = dict(centroid_mm=[1,2,3],outward_normal=[-.6,-.8,0],area_mm2=1000)
        loaded = dict(centroid_mm=[7,10,3],outward_normal=[.6,.8,0],area_mm2=1000)
        # sigma = -10^6 n tensor n, so the traction is -10^6 n on the loaded face.
        with path.open("w",encoding="utf-8",newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(COLUMNS)
            writer.writerow([.001,.002,.003,0,0,0,0,0,0,0,0,0])
            writer.writerow([.007,.01,.003,-3e-6,-4e-6,0,-360000,-640000,0,-480000,0,0])
        result = audit_csv(path,fixed,loaded,[])
        self.assertEqual(result["fixed_end_rows"],1)
        self.assertEqual(result["loaded_end_rows"],1)
        for actual, expected in zip(result["loaded_end_force_proxy_N"],[-600,-800,0]):
            self.assertAlmostEqual(actual,expected)
        self.assertAlmostEqual(result["peak"]["magnitude_mm"],.005)


if __name__ == "__main__":
    unittest.main()
