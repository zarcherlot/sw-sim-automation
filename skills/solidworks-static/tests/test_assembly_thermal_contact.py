from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from assembly_thermal_contact import contact_operator


def subdivided_face(corners, triangles, start):
    xy = list(corners)
    midside = {}
    entries = []
    for triangle in triangles:
        nodes = list(triangle)
        a, b, c = triangle
        for i, j in ((a, b), (b, c), (c, a)):
            edge = tuple(sorted((i, j)))
            if edge not in midside:
                midside[edge] = len(xy)
                xy.append((corners[i] + corners[j]) / 2)
            nodes.append(midside[edge])
        entries.append(nodes)
    return np.array(xy), np.array(entries) + start


class ThermalInterfaceOperator(unittest.TestCase):
    def test_nonmatching_complete_tri6_faces_transfer_signed_heat(self):
        square = np.array([(0., 0.), (1., 0.), (1., 1.), (0., 1.)])
        left, first = subdivided_face(square, [(0, 1, 2), (0, 2, 3)], 0)
        right, second = subdivided_face(square, [(1, 0, 3), (3, 2, 1)], len(left))
        matrix, area = contact_operator(np.vstack([left, right]), first, second, 0.02)
        theta = np.r_[10 + 3*left[:, 0] - 2*left[:, 1], 4 + 2*right[:, 0] + 2*right[:, 1]]
        reaction = matrix @ theta
        self.assertAlmostEqual(area, 1.0)
        self.assertAlmostEqual(reaction[:len(left)].sum(), 225.0)
        self.assertAlmostEqual(reaction[len(left):].sum(), -225.0)
        np.testing.assert_allclose(matrix @ np.ones(len(theta)), 0, atol=1e-12)

    def test_interface_with_incomplete_overlap_is_rejected(self):
        square = np.array([(0., 0.), (1., 0.), (1., 1.), (0., 1.)])
        left, first = subdivided_face(square, [(0, 1, 2), (0, 2, 3)], 0)
        right, second = subdivided_face(square + [0.03, 0.0], [(0, 1, 3), (3, 1, 2)], len(left))
        with self.assertRaisesRegex(ValueError, "same complete interface"):
            contact_operator(np.vstack([left, right]), first, second, 0.02)
