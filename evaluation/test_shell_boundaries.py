import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
try:
    from check_shell_ends import compare, match_terminals, source_ends
    from check_longitudinal_edges import compare_boundaries
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeWire, BRepBuilderAPI_Sewing
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.GC import GC_MakeArcOfCircle
    from OCP.gp import gp_Pnt, gp_Vec
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
except ModuleNotFoundError as error:
    if error.name and (error.name == "OCP" or error.name.startswith("OCP.")):
        raise unittest.SkipTest("The optional Open CASCADE Python binding is unavailable")
    raise


def chain(points):
    edges=[]
    for a,b in zip(points,points[1:]):
        edges.append({"ids":[a,b],"points_mm":[[0,a,0],[0,b,0]],"length_mm":abs(b-a)})
    return {"station_mm":0,"edges":edges}


class EndBoundaryChecks(unittest.TestCase):
    def test_closed_component_keeps_location_across_reversal_and_subdivision(self):
        def polygon(points):
            edges = []
            for a, b in zip(points, points[1:] + points[:1]):
                p, q = [0, *a], [0, *b]
                edges.append(dict(ids=[a, b], points_mm=[p, q], length_mm=math.dist(p, q)))
            return dict(station_mm=0, edges=edges)

        square = polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
        split = polygon([(1, 1), (1, 0), (.5, 0), (0, 0), (0, 1)])
        moved = polygon([(100, 0), (101, 0), (101, 1), (100, 1)])
        self.assertTrue(compare(square, split, .001, .001)["measured_boundaries_match"])
        for end in (square, moved):
            end["edges"].extend(chain([5, 6])["edges"])
        result = compare(square, moved, .001, .001)
        self.assertTrue(result["terminal_correspondence"])
        self.assertEqual(result["length_difference_mm"], 0)
        self.assertFalse(result["closed_component_correspondence"])
        self.assertFalse(result["measured_boundaries_match"])

    def test_periodic_edges_match_by_trimmed_extents_and_require_distinct_partners(self):
        def rings(centers, *, angle=0):
            edges = []
            for i, y in enumerate(centers):
                seam = [0, y + math.cos(angle), math.sin(angle)]
                edges.append(dict(ids=[i, i], points_mm=[seam, seam], length_mm=2*math.pi,
                                  bounding_box_mm=[0, y-1, -1, 0, y+1, 1]))
            return dict(station_mm=0, edges=edges)

        source = rings([0, 3, 9])
        native = rings([9, 0, 3], angle=math.pi/2)
        self.assertTrue(compare(source, native, .001, .001)["measured_boundaries_match"])
        self.assertFalse(compare(source, rings([0, 0, 9]), .001, .001)["measured_boundaries_match"])
        native["edges"][0]["bounds_error_mm"] = .002
        self.assertFalse(compare(source, native, .001, .001)["measured_boundaries_match"])
        native["edges"][0]["bounds_error_mm"] = 0
        del native["edges"][0]["bounding_box_mm"]
        self.assertFalse(compare(source, native, .001, .001)["measured_boundaries_match"])

    def test_shared_end_trim_extends_envelope_without_becoming_a_free_edge(self):
        join, crown, tip = [gp_Pnt(0, y, z) for y, z in [(-1, 0), (0, 1), (1, 0)]]
        shared = BRepBuilderAPI_MakeEdge(GC_MakeArcOfCircle(join, crown, tip).Value()).Edge()
        single = BRepBuilderAPI_MakeEdge(gp_Pnt(0, -3, 0), join).Edge()
        sew = BRepBuilderAPI_Sewing()
        for edge, direction in [(shared, gp_Vec(10, 0, 0)), (shared, gp_Vec(10, 0, 1)),
                                (single, gp_Vec(10, 0, 0))]:
            sew.Add(BRepPrimAPI_MakePrism(edge, direction).Shape())
        sew.Perform()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "shared-arc.step"
            writer = STEPControl_Writer()
            self.assertEqual(writer.Transfer(sew.SewedShape(), STEPControl_AsIs), IFSelect_RetDone)
            self.assertEqual(writer.Write(str(path)), IFSelect_RetDone)
            low, high = source_ends(path, "X", (0, 10), 0.001)
        boundary = compare(low, chain([-3, -1]), 1e-5, 1e-5)
        self.assertTrue(boundary["measured_boundaries_match"])
        self.assertEqual(boundary["step"]["edge_count"], 1)
        self.assertAlmostEqual(boundary["step"]["trimmed_curve_bounds_mm"][5], 0, places=6)
        all_trims = boundary["step"]["all_trim_curves"]
        self.assertEqual((all_trims["edge_count"], all_trims["shared_or_seam_edge_count"]), (2, 1))
        self.assertAlmostEqual(all_trims["shared_or_seam_length_mm"], math.pi, places=6)
        self.assertAlmostEqual(all_trims["length_mm"], 2 + math.pi, places=6)
        self.assertAlmostEqual(all_trims["bounding_box_mm"][5], 1, places=6)
        self.assertEqual(high["all_trim_curves"]["shared_or_seam_edge_count"], 0)
        self.assertNotIn("all_trim_curves", boundary["native"])

    def test_trimmed_end_envelope_includes_arc_bulge_between_vertices(self):
        start, join, crown, tip = [gp_Pnt(0, y, z) for y, z in [(-3, 0), (-1, 0), (0, 1), (1, 0)]]
        straight = BRepBuilderAPI_MakeEdge(start, join).Edge()
        bend = BRepBuilderAPI_MakeEdge(GC_MakeArcOfCircle(join, crown, tip).Value()).Edge()
        wire = BRepBuilderAPI_MakeWire(straight, bend).Wire()
        sheet = BRepPrimAPI_MakePrism(wire, gp_Vec(10, 0, 0)).Shape()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "curved-end.step"
            writer = STEPControl_Writer()
            self.assertEqual(writer.Transfer(sheet, STEPControl_AsIs), IFSelect_RetDone)
            self.assertEqual(writer.Write(str(path)), IFSelect_RetDone)
            ends = source_ends(path, "X", (0, 10), 0.001)
        for end in ends:
            self.assertEqual(len(end["edges"]), 2)
            self.assertAlmostEqual(max(p[2] for edge in end["edges"] for p in edge["points_mm"]), 0)
            native = {"station_mm": end["station_mm"], "edges": [
                {key: edge[key] for key in ("ids", "points_mm", "length_mm")} for edge in end["edges"]
            ]}
            pair = compare(end, native, 0.01, 0.001)
            x = end["station_mm"]
            for actual, expected in zip(pair["step"]["trimmed_curve_bounds_mm"], [x, -3, 0, x, 1, 1]):
                self.assertAlmostEqual(actual, expected, places=6)
            self.assertNotIn("trimmed_curve_bounds_mm", pair["native"])

    def test_subdivision_preserves_chain(self):
        result=compare(chain([0,2]),chain([0,1,2]),1e-6,1e-6)
        self.assertTrue(result["measured_boundaries_match"])
        self.assertEqual(result["step"]["edge_count"],1)
        self.assertEqual(result["native"]["edge_count"],2)
        diagnostic = result["edge_length_diagnostics"]
        self.assertEqual(diagnostic["pairs"], [])
        self.assertEqual(diagnostic["unpaired_step_edges"], [1])
        self.assertEqual(diagnostic["unpaired_native_edges"], [1, 2])

    def test_individual_arc_differences_survive_reversal_and_cancellation(self):
        source, native = chain([0, 1, 2]), chain([2, 1, 0])
        native["edges"][0]["length_mm"] += 0.25
        native["edges"][1]["length_mm"] -= 0.25
        result = compare(source, native, 0.01, 0.001)
        self.assertTrue(result["measured_boundaries_match"])
        pairs = result["edge_length_diagnostics"]["pairs"]
        self.assertEqual([(p["step_edge"], p["native_edge"], p["length_difference_mm"]) for p in pairs],
                         [(1, 2, -0.25), (2, 1, 0.25)])

    def test_edges_with_indistinguishable_endpoints_remain_unpaired(self):
        for a, b in [(chain([0, 1, 0]), chain([0, 1])), (chain([0, 1]), chain([0, 1, 0]))]:
            diagnostic = compare(a, b, 1e-6, 1e-6)["edge_length_diagnostics"]
            self.assertEqual(diagnostic["pairs"], [])
            self.assertEqual(len(diagnostic["unpaired_step_edges"]), len(a["edges"]))
            self.assertEqual(len(diagnostic["unpaired_native_edges"]), len(b["edges"]))

    def test_missing_trace_or_extra_connection_is_detected(self):
        reference=chain([0,1,2,3])
        self.assertFalse(compare(reference,chain([0,1,2]),0.01,0.01)["measured_boundaries_match"])
        branched=chain([0,1,2,3])
        branched["edges"].extend(chain([1,4])["edges"])
        self.assertFalse(compare(reference,branched,4,4)["measured_boundaries_match"])

    def test_terminal_matching_requires_distinct_native_vertices(self):
        a=[[0,0,0],[0.05,0,0]]
        b=[[0,0,0],[1,0,0]]
        self.assertFalse(match_terminals(a,b,0.1))
        self.assertTrue(match_terminals(a,list(reversed(a)),0.001))


class LongitudinalBoundaryChecks(unittest.TestCase):
    def setUp(self):
        def edge(a, b, p, q):
            return dict(ids=[a, b], points_mm=[p, q], length_mm=math.dist(p, q),
                        bounding_box_mm=[min(v) for v in zip(p, q)] + [max(v) for v in zip(p, q)])

        self.edges = [edge(1, 2, [0, 0, 0], [0, 2, 0]), edge(3, 4, [10, 0, 0], [10, 2, 0]),
                      edge(1, 5, [0, 0, 0], [4, 0, 0]), edge(5, 3, [4, 0, 0], [10, 0, 0]),
                      edge(2, 4, [0, 2, 0], [10, 2, 0])]

    def check(self):
        return compare_boundaries(self.edges, "X", [0, 10], .001, .005, .005, 2)

    def test_split_chain_keeps_topological_continuity(self):
        result = self.check()
        self.assertEqual(result["status"], "matched")
        self.assertEqual(sorted(len(rail["segments"]) for rail in result["rails"]), [1, 2])

    def test_coincident_but_unjoined_vertices_are_not_stitched(self):
        self.edges[3]["ids"][0] = 6
        result = self.check()
        self.assertEqual(result["status"], "mismatch")
        self.assertIn("unexpected_chain_count", result["issues"])
        self.assertTrue(any("expected_one_chain_between_end_terminals" in rail["issues"] for rail in result["rails"]))

    def test_transverse_departure_is_measured_over_the_edge(self):
        self.edges[-1]["bounding_box_mm"][4] += .1
        self.edges[-1]["length_mm"] += .01
        result = self.check()
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["rails"][-1]["issues"], ["edge_is_not_axial", "transverse_departure"])


if __name__=="__main__":
    unittest.main()
