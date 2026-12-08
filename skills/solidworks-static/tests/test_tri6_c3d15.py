import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from ccx_nonlinear_history import LoadHistory, c3d15_reaction
from tri6_c3d15 import transfer, wedge_jacobians


class ContinuumTransferTests(unittest.TestCase):
    def setUp(self):
        # A translated rectangular patch with a shared edge and mixed triangle orientation.
        self.nodes = {
            10:(.003,.002,0), 20:(.005,.002,0), 30:(.003,.004,0), 40:(.005,.004,0),
            50:(.004,.002,0), 60:(.004,.003,0), 70:(.003,.003,0), 80:(.005,.003,0), 90:(.004,.004,0)
        }
        self.elements = {101:(10,20,30,50,60,70), 109:(20,30,40,60,90,80)}
        self.directors = dict.fromkeys(self.nodes, (0,0,1))
        self.spec = {
            "length_unit":"mm", "thickness":.2, "geometry_tolerance":1e-6,
            "mirrors":[{"axis":"X", "coordinate":3, "edge_nodes":[10,30,70]},
                       {"axis":"Y", "coordinate":2, "edge_nodes":[10,20,50]}],
            "point_restraints":[{"node":10,"dofs":[3]}],
            "point_loads":[{"node":20,"force":[-1,0,0]},{"node":30,"force":[0,1,0]}]
        }

    def test_centered_connected_transfer_with_two_point_loads(self):
        xyz, conn, fixed, loads, metadata = transfer(self.nodes, self.elements, self.directors, self.spec)
        self.assertEqual(xyz.shape, (22,3))
        self.assertEqual(conn.shape, (2,15))
        self.assertEqual(len(set(conn[0]) & set(conn[1])), 8)
        self.assertEqual(metadata["reoriented_triangles"], 1)
        self.assertEqual(metadata["load_resultant"], [-1,1,0])
        self.assertTrue(np.allclose(wedge_jacobians(xyz, conn-1), .4))
        self.assertEqual(len(fixed), 17)
        self.assertEqual(loads, {(20,1):-1, (21,2):1})
        self.assertEqual(set(d for n,d in fixed if n==19), {1,2,3})
        for axis,mirror in enumerate(metadata["mirrors"]):
            for n in mirror["wedge_nodes"]:
                self.assertAlmostEqual(xyz[n-1,axis], mirror["coordinate"])

    def test_rejects_partial_edge(self):
        self.spec["mirrors"][0]["edge_nodes"] = [10,30]
        with self.assertRaisesRegex(ValueError, "complete exterior"):
            transfer(self.nodes, self.elements, self.directors, self.spec)

    def test_rejects_normal_crossing_mirror(self):
        self.directors[30] = (.03,0,1)
        with self.assertRaisesRegex(ValueError, "director crosses"):
            transfer(self.nodes, self.elements, self.directors, self.spec)

    def test_rejects_missing_rigid_translation_support(self):
        self.spec["point_restraints"] = []
        with self.assertRaisesRegex(ValueError, "rigid translation"):
            transfer(self.nodes, self.elements, self.directors, self.spec)

    def test_forc_split_reacts_in_current_configuration(self):
        deck = LoadHistory({1:(0,1,0),2:(1,0,0)}, (1,), {}, {}, {1:{1,3}},
                           element_types=frozenset({"C3D15"}))
        row = {"force_N":[10.,0.,0.]}
        c3d15_reaction(row, deck, {1:(-5,0,0),2:(5,0,.02)}, {1:(0,1,0),2:(0,2,0)},
                      {(1,1):5,(2,1):5}, (0,0,-20), 1, 1)
        self.assertEqual(row["reaction_N"], [-10,0,0])
        self.assertEqual(row["reaction_moment_loaded_configuration_Nm"], [0,0,20])
        self.assertEqual(row["moment_residual_Nm"], 0)
        self.assertEqual(row["force_residual_N"], 0)
        self.assertEqual(row["max_fixed_displacement_mm"], 0)
        self.assertEqual(row["max_free_force_residual_N"], .02)


if __name__ == "__main__":
    unittest.main()
