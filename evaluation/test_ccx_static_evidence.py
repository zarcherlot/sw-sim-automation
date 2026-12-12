import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from struct import pack, unpack

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from ccx_static_evidence import (
    audit, audit_c3d10_grouped_traction, audit_c3d10_planar_traction, read_deck, read_displacement, sample_displacements,
)


DECK = """*NODE
10,0,0,0
20,9.00000501,0,0
30,0,1,0
40,0,0,1
*ELEMENT, TYPE=C3D4
2,10,20,30,40
*NSET, NSET=Base, GENERATE
10,10,1
*MATERIAL, NAME=Isotropic
*ELASTIC
210000,0.3
*STEP
*STATIC
*BOUNDARY
Base,1,3,0
*CLOAD
** node loads on shape: Region A
20,2,-3.
40,1,4.
*END STEP
"""


QUADRATIC_DECK = """*NODE
1,0,0,0
2,2,0,0
3,0,2,0
4,0,0,2
5,1,-0.2,0
6,1,1,0
7,0,1,0
8,0,0,1
9,1,0,1
10,0,1,1
*ELEMENT, TYPE=C3D10
1,1,2,3,4,5,6,7,8,9,10
*NSET,NSET=Support
1,3,4,7,8,10
*ELASTIC
3000,0.36
*STEP
*STATIC
*BOUNDARY
Support,1,3,0
*CLOAD
** node loads on shape: Loaded plane
1,1,0
2,1,0
3,1,0
5,1,-3
6,1,-3
7,1,-3
*END STEP
"""
FIXED_PLANE = {"face_index": 8, "type": "plane", "area_mm2": 2.0, "centroid_mm": [0, 2/3, 2/3],
               "outward_normal": [-1, 0, 0], "bbox_mm": [0, 0, 0, 0, 2, 2]}
LOADED_PLANE = {"face_index": 12, "type": "plane", "area_mm2": 2.2, "centroid_mm": [2/3, 2/3, 0],
                "outward_normal": [0, 0, -1], "bbox_mm": [0, -0.2, 0, 2, 2, 0]}

CURVED_DECK = """*NODE
1,1,0,0
2,0,1,0
3,1,0,1
4,0,-1,0
5,0.707106781186548,0.707106781186548,0
6,0.707106781186548,0.707106781186548,0.5
7,1,0,0.5
8,0.707106781186548,-0.707106781186548,0
9,0,0,0
10,0.707106781186548,-0.707106781186548,0.5
*ELEMENT, TYPE=C3D10
1,1,3,2,4,7,6,5,8,10,9
*NSET,NSET=Base
1,2,4,5,8,9
*ELASTIC
3000,0.36
*STEP
*STATIC
*BOUNDARY
Base,1,3,0
*CLOAD
** node loads on shape: Positive arc
1,2,0
5,2,-1
6,2,-1
7,2,-1
** node loads on shape: Negative arc
7,2,2
8,2,2
10,2,2
*END STEP
"""
END_PLANE = {"face_index": 11, "type": "plane", "area_mm2": 1.414, "centroid_mm": [0.5, 0, 0],
             "outward_normal": [0, 0, -1], "bbox_mm": [0, -1, 0, 1, 1, 0]}
CYLINDER = {"type": "cylinder", "area_mm2": 0.785, "radius_mm": 1.0,
            "axis_point_mm": [0, 0, 0], "axis_direction": [0, 0, 1]}
POSITIVE_ARC = CYLINDER | {"face_index": 12, "bbox_mm": [0, 0, 0, 1, 1, 1]}
NEGATIVE_ARC = CYLINDER | {"face_index": 13, "bbox_mm": [0, -1, 0, 1, 0, 1]}


def vectors(values):
    def row(node, xyz):
        return f" -1{node:10d}" + "".join(f"{v:12.5E}" for v in xyz) + "\n"
    return "".join(row(node, xyz) for node, xyz in values.items()) + " -3\n"


DISP = (" -4  DISP\n -5  D1\n -5  D2\n -5  D3\n"
        + vectors({10: (0, 0, 0), 20: (0.01, -0.02, -0.02), 30: (0, 0, 0), 40: (0, 0, 0)}))


# Approved quadratic facets and signed resultants are separate from the deck under test.
FIXED_PLANE.update(trim_facets=[[1,3,4,7,10,8]], area_relative_tolerance=.001)
LOADED_PLANE.update(trim_facets=[[1,2,3,5,6,7]], area_relative_tolerance=.001, force_N=[-9,0,0],
                    moment_about_model_origin_Nm=[0,0,.0054], force_tolerance_N=1e-8, moment_tolerance_Nm=1e-9)
END_PLANE.update(trim_facets=[[1,2,4,5,9,8]], area_relative_tolerance=.001)
for arc, ids, fy in [(POSITIVE_ARC,[1,2,3,5,6,7],-3), (NEGATIVE_ARC,[1,3,4,7,10,8],6)]:
    arc.update(trim_facets=[ids], area_relative_tolerance=.03, force_N=[0,fy,0], force_tolerance_N=1e-8,
               moment_about_model_origin_Nm=[-fy/3000,0,fy*(1+2**.5)/3000], moment_tolerance_Nm=1e-9)


class CalculixEvidenceTest(unittest.TestCase):
    def test_shared_quadratic_edges_have_unique_nodes_and_winding(self):
        from ccx_static_evidence import c3d10_boundary_facets
        one = tuple(range(1,11))
        valid = (1,3,2,11,7,6,5,12,13,14)
        self.assertEqual(len(c3d10_boundary_facets([one,valid])), 6)
        for other in [(1,3,2,11,6,7,5,12,13,14), (1,2,3,11,5,6,7,12,13,14),
                      (1,3,2,11,15,6,5,12,13,14), (1,3,2,11,7,6,5,12,13,5)]:
            with self.assertRaises(ValueError):
                c3d10_boundary_facets([one,other])

    def test_trim_area_direction_and_resultant(self):
        self.inp.write_text(QUADRATIC_DECK, encoding="ascii")
        deck = read_deck(self.inp)
        for wrong in [dict(area_mm2=.22),dict(force_N=[9,0,0]),dict(trim_facets=[[1,3,4,7,10,8]]),
                      dict(trim_facets=[]),dict(moment_about_model_origin_Nm=[0,0,0]),
                      dict(outward_normal=[0,0,1])]:
            with self.subTest(wrong=wrong):
                report = audit_c3d10_planar_traction(deck,[FIXED_PLANE],LOADED_PLANE | wrong,"mm","N")
                self.assertFalse(report["matched"])
        self.inp.write_text(QUADRATIC_DECK.replace("4,0,0,2", "4,0,0,-2"), encoding="ascii")
        with self.assertRaisesRegex(ValueError, "Jacobian"):
            audit_c3d10_planar_traction(read_deck(self.inp),[FIXED_PLANE],LOADED_PLANE,"mm","N")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.inp = Path(directory.name) / "solid.inp"
        self.frd = Path(directory.name) / "solid.frd"
        self.inp.write_text(DECK, encoding="ascii")

    def write_frd(self, nodes, fields=DISP):
        # The source writer may round to float32 before converting to ASCII.
        coords = {node: tuple(unpack("f", pack("f", v))[0] for v in xyz) for node, xyz in nodes.items()}
        self.frd.write_text("    2C\n" + vectors(coords) + fields, encoding="ascii")

    def test_vector_resultants_and_nodal_magnitude(self):
        deck = read_deck(self.inp)
        self.write_frd(deck.nodes)
        result = audit(deck, read_displacement(self.frd, deck.nodes), "mm", "kN")
        self.assertEqual(result["elements_by_type"], {"C3D4": 1})
        self.assertEqual(result["restrained_nodes_by_dof"], {"1,2,3": 1})
        self.assertEqual(result["cload"]["force_N"], [4000.0, -3000.0, 0.0])
        self.assertEqual(result["cload_groups"]["Region A"], result["cload"])
        self.assertAlmostEqual(result["cload"]["moment_about_model_origin_Nm"][1], 4)
        self.assertAlmostEqual(result["cload"]["moment_about_model_origin_Nm"][2], -3 * deck.nodes[20][0])
        self.assertAlmostEqual(result["displacement"]["whole_model_max_mm"], 0.03)
        self.assertEqual(result["displacement"]["node"], 20)

    def test_repeated_node_loads_accumulate_within_and_across_groups(self):
        source = DECK.replace("*END STEP", """20,2,1
30,3,0
** node loads on shape: Region B
20,2,5
30,3,0
40,1,-4
*CLOAD
** node loads on shape: Region B
20,2,-1
*END STEP""")
        self.inp.write_text(source, encoding="ascii")
        deck = read_deck(self.inp)
        self.assertEqual(deck.loads, {(20, 2): 2, (30, 3): 0, (40, 1): 0})
        self.assertEqual(deck.load_groups["Region A"], {(20, 2): -2, (30, 3): 0, (40, 1): 4})
        self.assertEqual(deck.load_groups["Region B"], {(20, 2): 4, (30, 3): 0, (40, 1): -4})
        result = audit(deck, None, "mm", "N")
        self.assertEqual(result["cload"]["force_N"], [0, 2, 0])
        self.assertEqual(result["cload_groups"]["Region A"]["force_N"], [4, -2, 0])
        self.assertEqual(result["cload_groups"]["Region B"]["force_N"], [-4, 4, 0])

    def test_point_samples_require_a_unique_node_in_coordinate_tolerance(self):
        deck = read_deck(self.inp)
        self.write_frd(deck.nodes)
        field = read_displacement(self.frd, deck.nodes)
        points_mm = [(9000., 0., 0.), (0., 500., 0.), (0., 2500., 0.)]
        matched, ambiguous, outside = sample_displacements(deck, field, points_mm, 510., "m")

        self.assertEqual(matched["status"], "matched")
        self.assertEqual(matched["nearest_node"], 20)
        self.assertAlmostEqual(matched["distance_mm"], 0.00501)
        self.assertEqual(matched["vector_mm"], [10., -20., -20.])
        self.assertAlmostEqual(matched["magnitude_mm"], 30.)
        self.assertEqual(ambiguous["status"], "ambiguous")
        self.assertEqual(ambiguous["nodes_in_tolerance"], 2)
        self.assertNotIn("magnitude_mm", ambiguous)
        self.assertEqual(outside["status"], "outside_tolerance")
        self.assertEqual(outside["nearest_node"], 30)
        self.assertNotIn("vector_mm", outside)

    def test_matching_ids_are_insufficient_if_geometry_differs(self):
        deck = read_deck(self.inp)
        self.write_frd(dict(deck.nodes) | {40: (0, 0, 1.001)})
        with self.assertRaisesRegex(ValueError, "coordinates differ"):
            read_displacement(self.frd, deck.nodes)

    def test_extra_load_keyword_and_multiple_fields_require_separate_interpretation(self):
        self.inp.write_text(DECK.replace("*END STEP", "*DLOAD\n2,GRAV,1,0,0,-1\n*END STEP"), encoding="ascii")
        with self.assertRaisesRegex(ValueError, "DLOAD"):
            read_deck(self.inp)
        self.inp.write_text(DECK, encoding="ascii")
        self.write_frd(read_deck(self.inp).nodes, DISP + DISP)
        with self.assertRaisesRegex(ValueError, "single saved DISP"):
            read_displacement(self.frd)

    def test_quadratic_planar_load_matches_with_zero_or_absent_corner_records(self):
        omitted = QUADRATIC_DECK.replace("1,1,0\n2,1,0\n3,1,0\n", "")
        for source, recorded_corners in ((QUADRATIC_DECK, 3), (omitted, 0)):
            with self.subTest(recorded_corners=recorded_corners):
                self.inp.write_text(source, encoding="ascii")
                report = audit_c3d10_planar_traction(read_deck(self.inp), [FIXED_PLANE], LOADED_PLANE, "mm", "N")
                load = report["load"]
                self.assertTrue(report["matched"])
                self.assertEqual(report["supports"]["expected_nodes"], 6)
                self.assertEqual(load["recorded_corner_nodes"], recorded_corners)
                self.assertEqual(load["active_corner_nodes"], 0)
                self.assertEqual(load["active_midside_nodes"], 3)
                self.assertEqual(load["force_N"], [-9, 0, 0])
                self.assertAlmostEqual(load["mesh_area_mm2"], 2.2)
                self.assertAlmostEqual(load["nodal_force_l1_relative_difference"], 0)

    def test_quadratic_planar_load_checks_distribution_and_boundary_with_same_resultant(self):
        shifted_weights = QUADRATIC_DECK.replace("5,1,-3\n6,1,-3", "5,1,-4\n6,1,-2")
        off_face = QUADRATIC_DECK.replace("6,1,-3", "9,1,-3")
        for source, extra_nodes in ((shifted_weights, 0), (off_face, 1)):
            with self.subTest(extra_nodes=extra_nodes):
                self.inp.write_text(source, encoding="ascii")
                report = audit_c3d10_planar_traction(read_deck(self.inp), [FIXED_PLANE], LOADED_PLANE, "mm", "N")
                self.assertTrue(report["supports"]["matched"])
                self.assertFalse(report["matched"])
                self.assertEqual(report["load"]["force_N"], [-9, 0, 0])
                self.assertEqual(report["load"]["extra_active_nodes"], extra_nodes)
                self.assertGreater(report["load"]["nodal_force_l1_relative_difference"], .2)
        absent_face = LOADED_PLANE | {"centroid_mm": [0.5, 0.5, 4], "bbox_mm": [0, 0, 4, 2, 2, 4]}
        with self.assertRaisesRegex(ValueError, "No exterior C3D10 facets match"):
            audit_c3d10_planar_traction(read_deck(self.inp), [FIXED_PLANE], absent_face, "mm", "N")

    def test_quadratic_planar_pairing_requires_complete_fixed_face_dofs(self):
        self.inp.write_text(QUADRATIC_DECK.replace("Support,1,3,0", "Support,1,2,0"), encoding="ascii")
        report = audit_c3d10_planar_traction(read_deck(self.inp), [FIXED_PLANE], LOADED_PLANE, "mm", "N")
        self.assertTrue(report["load"]["matched"])
        self.assertFalse(report["matched"])
        self.assertEqual(report["supports"]["partial_dof_nodes"], 6)

    def test_grouped_cylinders_pair_complete_midsides_across_a_shared_edge(self):
        self.inp.write_text(CURVED_DECK, encoding="ascii")
        deck = read_deck(self.inp)
        result = audit_c3d10_grouped_traction(deck, [END_PLANE], [POSITIVE_ARC, NEGATIVE_ARC], "mm", "N")
        self.assertTrue(result["matched"])
        self.assertEqual(result["facets_shared_between_regions"], 0)
        self.assertEqual(result["supports"]["expected_nodes"], 6)
        self.assertEqual(deck.loads[(7, 2)], 1)
        for region, label, force, recorded_corners in zip(
            result["loads"], ("Positive arc", "Negative arc"), (-3, 6), (1, 0), strict=True,
        ):
            self.assertEqual(region["matching_groups"], [label])
            group = region["groups"][label]
            self.assertEqual(group["force_N"], [0, force, 0])
            self.assertEqual(group["recorded_corner_nodes"], recorded_corners)
            self.assertEqual(group["active_corner_nodes"], 0)
            self.assertEqual(group["active_midside_nodes"], 3)
            self.assertAlmostEqual(group["nodal_force_l1_relative_difference"], 0.0)

    def test_grouped_cylinders_reject_wrong_weights_and_overlapping_facets(self):
        source = CURVED_DECK.replace("5,2,-1\n6,2,-1", "5,2,-1.25\n6,2,-0.75")
        self.inp.write_text(source, encoding="ascii")
        deck = read_deck(self.inp)
        result = audit_c3d10_grouped_traction(deck, [END_PLANE], [POSITIVE_ARC, NEGATIVE_ARC], "mm", "N")
        positive = result["loads"][0]
        self.assertFalse(result["matched"])
        self.assertEqual(positive["matching_groups"], [])
        self.assertEqual(positive["groups"]["Positive arc"]["force_N"], [0, -3, 0])
        self.assertGreater(positive["groups"]["Positive arc"]["nodal_force_l1_relative_difference"], .1)
        self.inp.write_text(CURVED_DECK, encoding="ascii")
        deck = read_deck(self.inp)
        overlapping = POSITIVE_ARC | {"face_index": NEGATIVE_ARC["face_index"]}
        result = audit_c3d10_grouped_traction(deck, [END_PLANE], [POSITIVE_ARC, overlapping], "mm", "N")
        self.assertFalse(result["matched"])
        self.assertEqual(result["facets_shared_between_regions"], 1)


class SignedEquilibriumTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.deck = self.root / "signed.inp"
        self.frd = self.root / "signed.frd"
        self.nodes = {1: (0, 0, 0), 2: (5, 0, 0), 3: (0, 4, 0), 4: (0, 0, 3)}
        self.forces = {1: (-10, 0, 9), 2: (0, 0, 6), 3: (0, 0, 0), 4: (10, 0, -15)}
        self.deck.write_text("""*NODE
1,0,0,0
2,5,0,0
3,0,4,0
4,0,0,3
*ELEMENT,TYPE=C3D4
1,1,2,3,4
*ELASTIC
30000,0.26
*BOUNDARY
1,1,3
2,1,3
3,1,3
*STEP
*STATIC
0.25,2.5
*CLOAD
4,1,10
4,3,-15
2,3,-2
*NODE FILE
U,RF
*END STEP
""", encoding="ascii")

    def write_frd(self, *, force_time=2.5, fourth_node=4):
        def frame(field, label, time, values):
            return (f"    1PSTEP 1 1 1\n  100CL  101 {time}\n -4  {field}\n"
                    + "".join(f" -5  {label}{n}\n" for n in (1, 2, 3)) + vectors(values))

        displacements = dict.fromkeys(self.nodes, (0, 0, 0)) | {4: (0.001, 0, -0.002)}
        connectivity = " -2" + "".join(f"{n:10d}" for n in (1, 2, 3, fourth_node))
        self.frd.write_text("    2C\n" + vectors(self.nodes) + f"    3C\n -1  1 3 0 1\n{connectivity}\n -3\n"
                            + frame("DISP", "D", 2.5, displacements)
                            + frame("FORC", "F", force_time, self.forces) + " 9999\n", encoding="ascii")

    def run_cli(self, code):
        script = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/ccx_static_evidence.py"
        result = subprocess.run([sys.executable, "-B", str(script), str(self.deck), "--frd", str(self.frd),
                                 "--length-unit", "mm", "--force-unit", "N", "--check-equilibrium", "1e-4", "1e-6"],
                                capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(code, result.returncode, result.stderr)
        return json.loads(result.stdout)["equilibrium"] if result.stdout else result.stderr

    def test_signed_support_reaction_subtracts_load_at_fixed_dof(self):
        self.write_frd()
        report = self.run_cli(0)
        self.assertEqual(report["step_time"], 2.5)
        self.assertEqual(report["applied_force_N"], [10, 0, -17])
        self.assertEqual(report["support_force_N"], [-10, 0, 17])
        self.assertEqual(report["applied_moment_about_model_origin_Nm"], [0, 0.04, 0])
        self.assertEqual(report["support_moment_about_model_origin_Nm"], [0, -0.04, 0])
        self.assertTrue(report["passed"])

    def test_static_audit_rejects_zero_transfer_and_a_free_dof_discrepancy(self):
        forces = self.forces.copy()
        self.forces[4] = (11, 0, -15)
        self.write_frd()
        report = self.run_cli(2)
        self.assertEqual(report["max_free_nodal_force_residual_N"], 1)
        self.assertEqual(report["force_residual_norm_N"], 0)
        self.forces = forces | {1: (0, 0, 0), 2: (0, 0, -2)}
        self.write_frd()
        report = self.run_cli(2)
        self.assertEqual(report["support_force_N"], [0, 0, 0])
        self.assertGreater(report["force_residual_norm_N"], 10)
        self.assertFalse(report["passed"])

    def test_static_audit_rejects_different_final_increment_or_connectivity(self):
        self.write_frd(force_time=2.4)
        self.assertIn("same final static increment", self.run_cli(2))
        self.write_frd(fourth_node=3)
        self.assertIn("differs from the executed deck", self.run_cli(2))


if __name__ == "__main__":
    unittest.main()
