"""Analytic patch tests, geometry guards and sign conventions for two-bolt recovery."""
from itertools import permutations
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import bolt_transfer as bt


def prism():
    # A 6 x 2 x 3 mm prism, centered about y=z=0. Six Tet10s with both orientations.
    coords = []
    cells = []
    for order in permutations(range(3)):
        vertices = np.vstack((np.zeros(3), np.cumsum(np.eye(3)[list(order)], axis=0)))
        pts = vertices*[6., 2., 3.]-[0., 1., 1.5]
        ids = []
        for row in [*pts, *((pts[a]+pts[b])/2 for a, b in bt.tet.EDGES)]:
            p = row.tolist()
            if p not in coords:
                coords.append(p)
            ids.append(coords.index(p))
        cells.append(ids)
    return np.array(coords), np.array(cells)


def annulus():
    # Extrude each Tri6 inward to a single tetrahedron. Only its top face enters the selector.
    top = []
    for r in (2., 3.):
        for a in np.arange(8)*np.pi/4:
            top.append([r*np.cos(a), r*np.sin(a), 0.])
    x, mids, cells = top.copy(), {}, []
    for i in range(8):
        j = (i+1) % 8
        for triangle in ([i, i+8, j], [j, i+8, j+8]):
            verts = [*triangle, len(x)]
            x.append([*np.mean(np.array(top)[triangle, :2], axis=0), -1.])
            tags = verts.copy()
            for a, b in bt.tet.EDGES:
                a, b = sorted((verts[a], verts[b]))
                if (a, b) not in mids:
                    p = np.mean([x[a], x[b]], axis=0)
                    if b < 16 and a//8 == b//8:
                        p *= (2 + a//8)/np.linalg.norm(p)
                    mids[a, b] = len(x)
                    x.append(p.tolist())
                tags.append(mids[a, b])
            cells.append(tags)
    x = np.array(x)
    ids = np.arange(len(x))*11+3
    outer = np.isclose(np.linalg.norm(x, axis=1), 3.) & (x[:, 2] == 0.)
    end = dict(center_m=[0., 0., 0.], normal=[0, 0, 1], hole_radius_m=.002, bearing_radius_m=.003,
               node_ids=ids[outer].tolist())
    return end, ids, x, np.array(cells), np.ones(len(x), dtype=bool)


class TransferMechanics(unittest.TestCase):
    def test_mixed_axial_and_pure_bending_on_both_end_sections(self):
        x, cells = prism()
        a, b, c = x.T
        e, nu, strain, curvature = 200000., .3, 1e-4, 2e-5
        u = np.column_stack((strain*a+curvature*a*b,
                             -nu*strain*b-curvature*(a*a+nu*(b*b-c*c))/2,
                             -nu*strain*c-nu*curvature*b*c))
        forces, ratio = bt.recover(x, cells, u, e, nu)
        self.assertAlmostEqual(ratio, 1.)
        for end, sign in ((0., -1.), (6., 1.)):
            q = a == end
            f, m = bt.wrench(x[q], forces[q], [end, 0, 0])
            np.testing.assert_allclose(f, [sign*120., 0, 0], atol=1e-10)
            # I_z = 2 mm^4, M_z = -E curvature I_z at the positive end.
            np.testing.assert_allclose(m, [0, 0, -sign*.008], atol=1e-12)
        np.testing.assert_allclose(forces[(a > 0.) & (a < 6.)], 0., atol=1e-10)
        self.assertAlmostEqual(.5*(u*forces).sum(), .5*e*6*(6*strain**2+2*curvature**2))

    def test_rigid_motion_has_no_force_on_curved_tetrahedron(self):
        x, cells = prism()
        x[cells[0, 4], 1] += .08
        u = np.cross([.01, -.02, .03], x)+[.2, 0., -.1]
        f, ratio = bt.recover(x, cells, u, 2e5, .28)
        self.assertLess(ratio, 1.)
        np.testing.assert_allclose(f, 0., atol=1e-9)

    def test_refuse_inversion_or_repeated_node(self):
        x, cells = prism()
        x[cells[0, 4]] = x[cells[0, 0]]
        with self.assertRaisesRegex(ValueError, "folded"):
            bt.recover(x, cells, 0*x, 1., 0.)
        cells[0, 4] = cells[0, 0]
        with self.assertRaisesRegex(ValueError, "connectivity"):
            bt.recover(x, cells, 0*x, 1., 0.)

    def test_reference_at_each_end_includes_lever_arm(self):
        for sign in (-1., 1.):
            bolt = dict(data_raw=[0, 30, 0, 30, 0, 0, 1000*sign, 1000, .2, 0, 0, .2, 0, 0, 0, 0],
                        axis_nut_to_head=[0, 0, sign], head=dict(center_m=[.03, .01, .02*sign]),
                        nut=dict(center_m=[.03, .01, 0]))
            expected = bt._expected(bolt)
            np.testing.assert_allclose(expected["head"][0], [0, -30, -1000*sign])
            np.testing.assert_allclose(expected["head"][1], [-.2, 0, 0])
            np.testing.assert_allclose(expected["nut"][0], [0, 30, 1000*sign])
            np.testing.assert_allclose(expected["nut"][1], [.2-.6*sign, 0, 0])
        bolt["data_raw"][11] *= 2
        with self.assertRaisesRegex(ValueError, "bending"):
            bt._expected(bolt)
        bolt["data_raw"][11] /= 2
        bolt["data_raw"][12] = .01
        with self.assertRaisesRegex(ValueError, "torque"):
            bt._expected(bolt)

    def test_absolute_limits_use_vector_norms(self):
        z = np.zeros(3)
        limits = dict(force_tolerance_N=.5, moment_tolerance_Nm=.01)
        check = lambda f, m: bt._compare((np.array(f), np.array(m)), (z, z), z, limits)["within_balance_bounds"]
        self.assertTrue(check([.5, 0, 0], [0, 0, -.01]))
        self.assertFalse(check([.4, .4, 0], z))
        self.assertFalse(check(z, [.009, -.009, 0]))


class TransferSelections(unittest.TestCase):
    def test_outer_imprint_is_not_the_whole_footprint(self):
        end, ids, x, cells, component = annulus()
        nodes, loop, center, width = bt._annulus(end, ids, x, cells, component)
        self.assertEqual(width, dict(tri6_count=16, bore_corners=8, imprint_corners=8,
                                     interior_corners=0, spanning_tri6=16))
        self.assertEqual(len(loop), 16)
        self.assertEqual(len(nodes), 48)
        np.testing.assert_array_equal(ids[loop], end["node_ids"])
        np.testing.assert_array_equal(nodes, np.flatnonzero(x[:, 2] == 0))
        np.testing.assert_array_equal(center, [0., 0., 0.])

    def test_tied_corner_and_midside_use_global_ids_and_the_parent_edge(self):
        x, cells = prism()
        ids = np.arange(len(x))*9+4
        corner, mid = cells[0, [0, 4]]
        stress = np.zeros(len(ids))
        stress[[corner, mid]] = 7.
        checks = {"bolt_2_nut": {"node_ids": [int(ids[mid])]}}
        result = bt._peak_support(ids, x, cells[::-1], stress, checks)
        self.assertEqual(result["von_nodal_max_MPa"], 7.)
        a, b = result["points"]
        self.assertEqual(a["kind"], "corner")
        self.assertEqual(a["incident_tet10"], 6)
        self.assertIsNone(a["bearing"])
        self.assertEqual(b["bearing"], "bolt_2_nut")
        self.assertEqual(b["incident_tet10"], 2)
        self.assertEqual(b["kind"], "midside")
        self.assertEqual(b["parent_node_ids"], ids[cells[0, :2]].tolist())
        self.assertAlmostEqual(b["chord_mm"], 6.)

    def test_missing_imprint_node_wrong_side_and_interior_gap(self):
        end, ids, x, cells, component = annulus()
        with self.assertRaisesRegex(ValueError, "imprint"):
            bt._annulus(dict(end, node_ids=end["node_ids"][:-1]), ids, x, cells, component)
        with self.assertRaisesRegex(ValueError, "wrong material side"):
            bt._annulus(dict(end, normal=[0, 0, -1]), ids, x, cells, component)
        with self.assertRaises(ValueError):
            bt._annulus(end, ids, x, cells[1:], component)
        with self.assertRaisesRegex(ValueError, "imprint"):
            bt._annulus(end, ids, x, cells, ~component)

    def test_coincident_grids_are_not_merged(self):
        x, cells = prism()
        n = len(x)
        labels = bt._parts(np.vstack([cells, cells+n]), n*2)
        self.assertTrue(np.all(labels[:n] != labels[n:]))
        with self.assertRaisesRegex(ValueError, "disconnected"):
            bt._parts(cells, n)

    def test_nonconsecutive_ids_cannot_silently_choose_a_neighbour(self):
        ids = np.array([2, 11, 20])
        np.testing.assert_array_equal(bt._locate(ids, [20, 2]), [2, 0])
        with self.assertRaisesRegex(ValueError, "Unknown"):
            bt._locate(ids, [10])

    def test_curved_load_face_consistent_weights(self):
        # (r,s) -> (r, s+rs); Jacobian 1+r.  Integral = 2/3, x centroid = 3/8.
        corners = np.array([[0., 0, 0], [1., 0, 0], [0, 1., 0], [0, 0, 1.]])
        x = np.vstack([corners, corners[np.array(bt.tet.EDGES)].mean(axis=1)])
        x[5, 1] += .25
        face = np.array([6, 2, 1, 0, 4, 5])
        weights, area = bt._load_weights(np.arange(10)[None], face, x)
        self.assertAlmostEqual(weights.sum(), 2/3)
        self.assertAlmostEqual(weights @ x[face, 0]/weights.sum(), 3/8)
        self.assertAlmostEqual(area, .625)
        with self.assertRaises(ValueError):
            bt._load_weights(np.arange(10)[None], face[:-1], x)
        x[4, 2] += .001
        with self.assertRaisesRegex(ValueError, "Nonplanar"):
            bt._load_weights(np.arange(10)[None], face, x)


if __name__ == "__main__":
    unittest.main()
