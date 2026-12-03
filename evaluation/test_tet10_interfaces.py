import hashlib
import json
from itertools import combinations
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/solidworks-static/scripts'))
from audit_tet10_interfaces import audit


class InterfaceAuditTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.step = self.root / 'source.step'
        self.step.write_bytes(b'fixture CAD identity')
        self.step_hash = hashlib.sha256(self.step.read_bytes()).hexdigest()
        self.nodes = self.root / 'nodes.csv'
        self.elements = self.root / 'tet10.csv'
        self.probes = self.root / 'probes.json'

    def write_mesh(self, split_mid=False):
        points = [(0, 0, 0), (0, 1, 0), (0, 0, 1), (-1, 0, 0), (1, 0, 0)]
        edges, rows = {}, []
        for element_id, corners in [(51, (3, 0, 1, 2)), (79, (4, 2, 0, 1))]:
            mids = []
            for a, b in combinations(corners, 2):
                key = tuple(sorted((a, b)))
                if key not in edges or (split_mid and element_id == 79 and key == (0, 1)):
                    edges[key] = len(points)
                    points.append((np.array(points[a]) + points[b]) / 2)
                mids.append(edges[key])
            # Native input tables can use a different order for midside nodes.
            rows.append([element_id] + [2 * j + 10 for j in (*corners, *reversed(mids))])
        coords = np.column_stack((2 * np.arange(len(points)) + 10, points))
        np.savetxt(self.nodes, coords[::-1], delimiter=',', header='id,x_mm,y_mm,z_mm', comments='')
        np.savetxt(self.elements, rows[::-1], fmt='%d', delimiter=',',
                   header='id,' + ','.join(f'n{i}' for i in range(1, 11)), comments='')

    def run_witness(self, start, end, cad_hash=None):
        self.probes.write_text(json.dumps({
            'step_sha256': cad_hash or self.step_hash,
            'interfaces': [{'interface': 7, 'left_region': 14, 'right_region': 23,
                            'point_left_mm': start, 'point_right_mm': end}],
        }))
        return audit(self.nodes, self.elements, self.probes, self.step)['crossings'][0]

    def test_both_orientations_follow_same_six_nodes(self):
        self.write_mesh()
        a, b = [-.25, .19, .23], [.25, .19, .23]
        forward, reverse = self.run_witness(a, b), self.run_witness(b, a)
        self.assertEqual(forward['status'], 'connected')
        self.assertEqual(reverse['status'], 'connected')
        self.assertEqual(forward['element_ids'], [51, 79])
        self.assertEqual(reverse['element_ids'], [79, 51])
        self.assertEqual(len(forward['shared_tri6_node_ids'][0]), 6)
        self.assertEqual(forward['shared_tri6_node_ids'], reverse['shared_tri6_node_ids'])

    def test_one_tet_crosses_witness(self):
        self.write_mesh()
        result = self.run_witness([-.32, .15, .22], [-.1, .15, .22])
        self.assertEqual((result['status'], result['element_ids']), ('connected', [51]))

    def test_coincident_midpoint_with_other_id_breaks_connectivity(self):
        self.write_mesh(split_mid=True)
        result = self.run_witness([-.25, .19, .23], [.25, .19, .23])
        self.assertEqual(result['status'], 'tri6_node_ids_differ')
        self.assertEqual(result['left_face_node_ids'][:3], result['right_face_node_ids'][:3])
        self.assertEqual(len(set(result['left_face_node_ids']) & set(result['right_face_node_ids'])), 5)

    def test_uncovered_endpoint_and_line_on_boundary(self):
        self.write_mesh()
        self.assertEqual(self.run_witness([-2, .19, .23], [.2, .19, .23])['status'], 'endpoints_not_covered')
        self.assertEqual(self.run_witness([0, .15, .22], [0, .19, .22])['status'], 'ambiguous_boundary_witness')

    def test_invalid_provenance_and_zero_length(self):
        self.write_mesh()
        with self.assertRaisesRegex(ValueError, 'fingerprint'):
            self.run_witness([-.1, .1, .2], [.1, .1, .2], '0' * 64)
        with self.assertRaisesRegex(ValueError, 'distinct'):
            self.run_witness([-.1, .1, .2], [-.1, .1, .2])
        self.probes.write_text('[]')
        with self.assertRaisesRegex(ValueError, 'witness object'):
            audit(self.nodes, self.elements, self.probes, self.step)

    def test_fractional_connectivity_id_is_rejected(self):
        self.write_mesh()
        header, first, second = self.elements.read_text().splitlines()
        values = first.split(',')
        values[-1] = str(float(values[-1]) + .25)
        self.elements.write_text('\n'.join([header, ','.join(values), second]) + '\n')
        with self.assertRaisesRegex(ValueError, 'connectivity ID'):
            self.run_witness([-.25, .19, .23], [.25, .19, .23])


if __name__ == '__main__':
    unittest.main()
