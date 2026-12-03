"""Trace CAD-approved interface witness segments through a reopened straight-sided Tet10 mesh."""

import argparse
import json
from pathlib import Path

import numpy as np

from solid_buckling import TRIANGLES, TRIANGLE_MIDS, digest, read_tet10_tables


# Barycentric coordinates and the parameter along a witness both range from zero to one.
TOL = 1e-8
FACE_NODES = {
    next(i for i in range(4) if i not in corners): np.concatenate((corners, mids))
    for corners, mids in zip(TRIANGLES, TRIANGLE_MIDS)
}


def clipped_intervals(start, end, origin, inverse, lower, upper):
    near = np.flatnonzero(np.all((upper >= np.minimum(start, end)) &
                                (lower <= np.maximum(start, end)), axis=1))
    a = np.einsum('nij,nj->ni', inverse[near], start - origin[near])
    b = np.einsum('nij,nj->ni', inverse[near], end - origin[near])
    a = np.column_stack((1 - a.sum(axis=1), a))
    b = np.column_stack((1 - b.sum(axis=1), b))
    intervals = []
    for cell, at_start, change in zip(near, a, b - a):
        # Clip [0,1] against the four barycentric half-spaces of this tetrahedron.
        lo, hi = 0., 1.
        for value, slope in zip(at_start, change):
            if slope > 0:
                lo = max(lo, -value / slope)
            elif slope < 0:
                hi = min(hi, -value / slope)
            elif value < -TOL:
                hi = -1.
        if hi - lo > TOL:
            intervals.append((lo, hi, int(cell), at_start, change))
    return sorted(intervals, key=lambda step: (step[0], step[1], step[2]))


def face_at(cells, step, t):
    _, _, cell, a, delta = step
    bary = a + t * delta
    zero = np.flatnonzero(abs(bary) <= TOL)
    if len(zero) != 1 or np.min(bary) < -TOL:
        return None
    face = cells[cell, FACE_NODES[int(zero[0])]]
    return sorted(map(int, face[:3])) + sorted(map(int, face[3:]))


def trace_segment(start, end, element_ids, cells, geometry):
    steps = clipped_intervals(start, end, *geometry)
    result = {
        'element_ids': [int(element_ids[s[2]]) for s in steps],
        'segment_intervals': [[s[0], s[1]] for s in steps],
        'shared_tri6_node_ids': [],
    }
    if not steps or steps[0][0] > TOL or steps[-1][1] < 1 - TOL:
        return dict(result, status='endpoints_not_covered')
    for lo, hi, _, a, delta in steps:
        if np.min(a + ((lo + hi) / 2) * delta) <= TOL:
            return dict(result, status='ambiguous_boundary_witness')
    for left, right in zip(steps, steps[1:]):
        gap = right[0] - left[1]
        if abs(gap) > TOL:
            return dict(result, status='interval_gap' if gap > 0 else 'overlapping_cells')
        face_left = face_at(cells, left, left[1])
        face_right = face_at(cells, right, right[0])
        if face_left is None or face_right is None:
            return dict(result, status='ambiguous_edge_or_vertex_crossing')
        if face_left != face_right:
            return dict(result, status='tri6_node_ids_differ',
                        left_face_node_ids=face_left, right_face_node_ids=face_right)
        result['shared_tri6_node_ids'].append(face_left)
    return dict(result, status='connected')


def audit(nodes_path, elements_path, probes_path, step_path):
    paths = {'nodes': nodes_path, 'tet10': elements_path, 'probes': probes_path, 'source_step': step_path}
    hashes = {name: digest(path) for name, path in paths.items()}
    spec = json.loads(probes_path.read_bytes())
    if not isinstance(spec, dict) or not isinstance(spec.get('step_sha256'), str):
        raise ValueError('Expected a CAD witness object with a source STEP fingerprint')
    if spec['step_sha256'].lower() != hashes['source_step']:
        raise ValueError('Source STEP fingerprint differs from the CAD witness file')
    probes = spec.get('interfaces')
    if not isinstance(probes, list) or not probes:
        raise ValueError('Expected at least one CAD interface witness')
    ids, xyz, element_ids, tet, precision = read_tet10_tables(nodes_path, elements_path)
    corners = xyz[tet[:, :4]]
    basis = (corners[:, 1:] - corners[:, :1]).transpose(0, 2, 1)
    geometry = (corners[:, 0], np.linalg.inv(basis), corners.min(axis=1), corners.max(axis=1))
    cells = ids[tet]
    rows = []
    for probe in probes:
        interface, left, right = (probe[key] for key in ('interface', 'left_region', 'right_region'))
        if left == right or any(type(label) not in (str, int) for label in (interface, left, right)):
            raise ValueError('Expected an interface ID and two distinct CAD region IDs')
        points = np.asarray([probe['point_left_mm'], probe['point_right_mm']], dtype=float)
        if points.shape != (2, 3) or not np.isfinite(points).all() or np.array_equal(*points):
            raise ValueError('Expected distinct, finite 3D witness endpoints in mm')
        result = trace_segment(*points, element_ids, cells, geometry)
        rows.append(dict(interface=interface, regions=[left, right], **result))
    if any(digest(path) != hashes[key] for key, path in paths.items()):
        raise ValueError('An input changed during the interface audit')
    failed = sum(row['status'] != 'connected' for row in rows)
    single = sum(row['status'] == 'connected' and len(row['element_ids']) == 1 for row in rows)
    return {
        'schema': 'straight-tet10-interface-witnesses/1', 'sha256': hashes,
        'mesh_nodes': len(ids), 'mesh_elements': len(tet), 'coordinate_precision': precision,
        'parameter_and_barycentric_tolerance': TOL, 'witnesses_checked': len(rows),
        'single_tet': single, 'through_shared_tri6': len(rows) - single - failed,
        'failed_witnesses': failed, 'crossings': rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--nodes', required=True, type=Path, help='Native node table in mm')
    parser.add_argument('--tet10', required=True, type=Path, help='Native element table with four corners first')
    parser.add_argument('--step', required=True, type=Path, help='Source CAD identified by the witness file')
    parser.add_argument('--probes', required=True, type=Path, help='CAD-approved interface witnesses in global mm')
    parser.add_argument('--output', required=True, type=Path, help='New JSON result path')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('Choose a new output file')
    try:
        result = audit(args.nodes, args.tet10, args.probes, args.step)
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write('\n')
    except (KeyError, TypeError, ValueError, OSError, np.linalg.LinAlgError) as error:
        parser.exit(2, f'{error}\n')
    print(f"{result['witnesses_checked']} witnesses, {result['single_tet']} inside one Tet10, "
          f"{result['through_shared_tri6']} crossing Tri6 faces, {result['failed_witnesses']} unresolved")
    return 3 if result['failed_witnesses'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
