import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
try:
    from check_shell_ends import compare, match_terminals
    from check_longitudinal_edges import compare_boundaries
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
    def test_subdivision_preserves_chain(self):
        result=compare(chain([0,2]),chain([0,1,2]),1e-6,1e-6)
        self.assertTrue(result["measured_boundaries_match"])
        self.assertEqual(result["step"]["edge_count"],1)
        self.assertEqual(result["native"]["edge_count"],2)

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
