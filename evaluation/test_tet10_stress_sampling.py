"""Regression tests for recovering stress on a fixed Tet10 displacement field."""

from importlib.util import find_spec
from pathlib import Path
import sys
import unittest

if find_spec("numpy") is None or find_spec("scipy") is None:
    raise unittest.SkipTest("Tet10 stress recovery requires NumPy and SciPy")

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from tet10_stress_sampling import MESHIO_EDGES, recover


def tet10(vertices, tets):
    points = list(vertices)
    edge_nodes = {}
    cells = []
    for tet in tets:
        connectivity = list(tet)
        for i, j in MESHIO_EDGES:
            edge = tuple(sorted((tet[i], tet[j])))
            if edge not in edge_nodes:
                edge_nodes[edge] = len(points)
                points.append((vertices[edge[0]] + vertices[edge[1]]) / 2)
            connectivity.append(edge_nodes[edge])
        cells.append(connectivity)
    return np.array(points), np.array(cells)


class Tet10StressRecovery(unittest.TestCase):
    def test_affine_physical_displacement_recovers_constant_stress_on_curved_tet(self):
        vertices = np.array([[3, 5, 7], [5, 5, 7], [3, 8, 7], [3, 5, 11]], dtype=float)
        points, cells = tet10(vertices, [[0, 1, 2, 3]])
        points[4, 1] += 0.15
        gradient = np.array([[.002, .0003, -.0002], [-.0007, -.001, .0008], [.0009, .0004, .003]])
        displacement = points @ gradient.T + [0.005, -0.001, 0.003]
        e, nu = 205000, .29
        shear = e / (2 * (1 + nu))
        bulk = e / (3 * (1 - 2 * nu))
        strain = 0.5 * (gradient + gradient.T)
        dev = strain - np.eye(3) * np.trace(strain) / 3
        sigma = 2 * shear * dev + bulk * np.eye(3) * np.trace(strain)
        expected = sigma[[0, 1, 2, 0, 1, 0], [0, 1, 2, 1, 2, 2]]
        actual = recover(points, cells, displacement, e, nu)
        np.testing.assert_allclose(actual["stress"], np.tile(expected, (len(points), 1)), rtol=0, atol=1e-11)

    def test_shared_nodes_distinguish_tensor_and_scalar_averaging(self):
        vertices = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1], [0, 0, -1]], dtype=float)
        points, cells = tet10(vertices, [[0, 1, 2, 3], [0, 1, 2, 4]])
        displacement = np.zeros_like(points)
        displacement[:, 0] = .001 * np.abs(points[:, 2])
        actual = recover(points, cells, displacement, 100000, .25)
        shared = points[:, 2] == 0
        expected = np.sqrt(3) * 40
        self.assertTrue(np.array_equal(actual["incident_elements"][shared], np.full(6, 2)))
        np.testing.assert_allclose(actual["tensor_mean_then_von_mises"][shared], 0, atol=1e-12)
        np.testing.assert_allclose(actual["von_mises_then_scalar_mean"], expected, atol=1e-12)
        self.assertAlmostEqual(actual["max_unaveraged_element_node"]["value_MPa"], expected)

    def test_folded_mapping_is_rejected(self):
        vertices = np.vstack((np.zeros((1, 3)), np.eye(3)))
        points, cells = tet10(vertices, [[0, 1, 2, 3]])
        points[4, 0] = -0.5
        with self.assertRaisesRegex(ValueError, "Jacobian"):
            recover(points, cells, np.zeros_like(points), 100000, .25)


if __name__ == "__main__":
    unittest.main()
