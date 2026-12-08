import json
from math import pi
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from modal_ring import Circle, compare_levels, cycle_from_rows, solve, subspace_cosines_squared, uniform_ring


GROUPS = [[7, 8], [9, 10], [11, 12], [13, 14], [15, 16], [17]]
MATERIAL = (200e9, 75e9, 8000.)


def card(center=None, normal=None):
    return dict(center_m=center or [0, 0, 0], ring_normal=normal or [0, -1, 0],
                centerline_radius_m=.75, section_diameter_m=.075, geometry_tolerance_m=1e-7,
                mode_groups=GROUPS, mode_count=20)


def make_rows(circle, n):
    ring = uniform_ring(circle, n)
    points = dict(ring.points)
    rows = []
    for element, a, b in ring.elements:
        c = n+element
        mid = (points[a]+points[b])/2
        points[c] = circle.center + .9*(mid-circle.center)
        rows.append((element, a, b, c))
    return ring, points, rows


class FreeModalRing(unittest.TestCase):
    def test_one_cycle_with_reverse_repeat_and_coincident_closure(self):
        circle = Circle.from_card(card([1, 2, 3], [0.2, 0.4, 0.8]))
        _, points, rows = make_rows(circle, 32)
        a, b, c = rows[0][1:]
        points[101] = points[c].copy()
        points[102] = points[a].copy()
        rows[-1] = (32, 32, 102, 64)
        rows.append((33, b, a, 101))
        with self.assertRaisesRegex(ValueError, "confirmed single physical member"):
            cycle_from_rows(points, rows, circle)
        recovered = cycle_from_rows(points, rows, circle, True)
        proof = recovered.topology
        self.assertEqual(proof["physical_segments"], 32)
        self.assertEqual(proof["physical_nodes"], 32)
        self.assertEqual(proof["coincident_endpoints"], {"102": 1})
        self.assertNotIn(101, recovered.points)
        duplicate, = proof["repeated_segments"]
        self.assertEqual(duplicate["raw_element_ids"], [1, 33])
        self.assertEqual(duplicate["retained_element_id"], 1)
        json.dumps(proof, allow_nan=False)
        points[101] = circle.center + .95*(points[c]-circle.center)
        with self.assertRaisesRegex(ValueError, "different orientation"):
            cycle_from_rows(points, rows, circle, True)

    def test_missing_join_and_nonphysical_orientation_are_rejected(self):
        circle = Circle.from_card(card())
        _, points, rows = make_rows(circle, 48)
        last = rows.pop()
        del points[last[-1]]
        with self.assertRaisesRegex(ValueError, "single closed circular line"):
            cycle_from_rows(points, rows, circle)
        a, b, c = rows[0][1:]
        points[c] = .5*(points[a]+points[b])
        with self.assertRaisesRegex(ValueError, "invalid orientation"):
            cycle_from_rows(points, rows, circle)

    def test_six_rigid_directions_and_wave_four_pair_remain_under_refinement(self):
        circle = Circle.from_card(card())
        coarse, coarse_fields = solve(uniform_ring(circle, 48), circle, MATERIAL, GROUPS, 20)
        fine, fine_fields = solve(uniform_ring(circle, 96), circle, MATERIAL, GROUPS, 20)
        rigid = fine["rigid"]
        self.assertEqual(rigid["basis"], ["Tx", "Ty", "Tz", "Rx", "Ry", "Rz"])
        self.assertEqual(rigid["count"], 6)
        self.assertLess(max(rigid["normalized_force_residual"]), 1e-13)
        self.assertGreater(min(rigid["cosines_squared"]), 1-1e-9)
        exact_mass = MATERIAL[2]*pi*circle.radius*2*circle.area
        np.testing.assert_allclose(np.asarray(rigid["mass_gram"])[:3, :3], np.eye(3)*fine["assembled_mass_kg"], atol=1e-9)
        self.assertAlmostEqual(fine["assembled_mass_kg"]/exact_mass, 1, delta=.001)
        group = fine["groups"][-1]
        self.assertEqual((group["requested_indices"], group["physical_indices"]), ([17], [17, 18]))
        self.assertEqual((group["plane"], group["wave_number"]), ("in-plane", 4))
        self.assertEqual(group["hz"], fine["modes"][16]["hz"])
        self.assertGreater(min(group["curved_subspace_cosines_squared"]), .999)
        self.assertLess(abs(group["hz"]-group["curved_hz"]),
                        abs(coarse["groups"][-1]["hz"]-group["curved_hz"]))
        changes = compare_levels(coarse, coarse_fields["polar_fourier"], fine, fine_fields["polar_fourier"])
        self.assertTrue(all(c["maximum_relative_sorted_frequency_change"] < .005 for c in changes))
        self.assertTrue(all(min(c["subspace_cosines_squared"]) > .999 for c in changes))

    def test_subspace_comparison_is_independent_of_basis_direction(self):
        basis = np.eye(5)[:, :2]
        mixing = np.array([[0.6, 0.8], [-0.8, 0.6]])
        np.testing.assert_allclose(subspace_cosines_squared(basis, basis @ mixing), [1., 1.])
        np.testing.assert_allclose(subspace_cosines_squared(basis, np.eye(5)[:, 1:3]), [1., 0.])

    def test_standalone_ring_writes_fields_using_explicit_material(self):
        script = Path(__file__).resolve().parents[1]/"skills/solidworks-static/scripts/modal_ring.py"
        with TemporaryDirectory() as folder:
            root = Path(folder)
            request = root/"request.json"
            m = dict(young_Pa=MATERIAL[0], shear_Pa=MATERIAL[1], density_kg_m3=MATERIAL[2])
            request.write_text(json.dumps(dict(card([1, 2, 3], [0.2, 0.4, 0.8]), material=m)), encoding="utf-8")
            output = root/"result"
            result = subprocess.run([sys.executable, "-X", "utf8", "-B", str(script), str(request), str(output),
                                     "--segments", "48"], capture_output=True, text=True, encoding="utf-8", check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            spectrum = json.loads((output/"spectrum.json").read_text(encoding="utf-8"))
            self.assertEqual(spectrum["source"]["source"], "independent_uniform_polygon")
            self.assertEqual(spectrum["groups"][-1]["physical_indices"], [17, 18])
            with np.load(output/"modes.npz", allow_pickle=False) as fields:
                self.assertEqual(fields["modes"].shape[:2], (48, 6))
                self.assertTrue(np.isfinite(fields["polar_fourier"]).all())


if __name__ == "__main__":
    unittest.main()
