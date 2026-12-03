import csv
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from audit_crack_interface import EDGES, audit


class CrackInterfaceTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def example(self, *, welded=False, swapped_mids=False, incomplete=False, missing_front=False):
        # ABC is an intact triangle. ABD splits across both lips and meets ABC along AB.
        points = {1: (0, -1, 0), 2: (0, 1, 0), 3: (1, 0, 0), 4: (-1, 0, 0),
                  5: (-1, 0, 0), 6: (0, 0, -1), 7: (0, 0, 1)}
        upper_d = 4 if welded else 5
        mids = {}

        def midpoint(a, b):
            pair = tuple(sorted((a, b)))
            if pair not in mids:
                mid = max(points) + 1
                points[mid] = tuple((x + y) / 2 for x, y in zip(points[a], points[b]))
                mids[pair] = mid
            return mids[pair]

        elements = []
        for corners in ((1, 2, 3, 6), (2, 1, 3, 7), (1, 2, 4, 6), (2, 1, upper_d, 7)):
            elements.append([*corners, *(midpoint(corners[i], corners[j]) for i, j in EDGES)])
        if swapped_mids:
            elements[1][5], elements[1][6] = elements[1][6], elements[1][5]
        faces = []
        for side, d in (("outside", 4), ("inside", upper_d)):
            front = {1, 2, midpoint(1, 2)}
            for label, c in (("free", d), ("bond", 3)):
                face = front | {c, midpoint(1, c), midpoint(2, c)}
                if incomplete and label == "bond":
                    face.remove(3)
                faces.extend([side, label, n, *points[n]] for n in face)
            if missing_front:
                front.remove(midpoint(1, 2))
            faces.extend([side, "tip", n, *points[n]] for n in front)

        def write(name, header, rows):
            path = self.root / name
            with path.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(header)
                writer.writerows(rows)
            return path

        ns = write("nodes.csv", ["id", "x_mm", "y_mm", "z_mm"], ([i, *p] for i, p in points.items()))
        cs = write("tet.csv", ["id", *(f"n{i}" for i in range(1, 11))],
                   ([i, *t] for i, t in enumerate(elements, 1)))
        fs = write("faces.csv", ["side", "surface", "node", "x_mm", "y_mm", "z_mm"], faces)
        return audit(ns, cs, fs, ["outside", "inside"], "free", ["bond"], "tip")

    def test_oppositely_oriented_tets_and_coincident_free_lips(self):
        result = self.example()
        self.assertTrue(result["matched"])
        self.assertEqual(result["shared_front_nodes"], 3)
        self.assertEqual(result["ligament_patches"][0]["sides"][0]["owner_histogram"], {2: 1})
        self.assertEqual(result["lip_interior_nodes_by_side"], [3, 3])

    def test_fully_welded_lips(self):
        result = self.example(welded=True)
        self.assertFalse(result["matched"])
        self.assertEqual(result["free_lip_skins"][0]["wrong_owner_faces"], 1)
        self.assertGreater(result["lip_shared_nodes"], result["shared_front_nodes"])

    def test_identical_node_sets_with_wrong_edge_connectivity(self):
        result = self.example(swapped_mids=True)
        patch = result["ligament_patches"][0]
        self.assertFalse(result["matched"])
        self.assertEqual(patch["mismatched_ids"], 0)
        self.assertEqual(patch["sides"][0]["owner_histogram"], {1: 2})

    def test_incomplete_face_selection_and_incomplete_explicit_front(self):
        self.assertFalse(self.example(incomplete=True)["matched"])
        result = self.example(missing_front=True)
        self.assertFalse(result["matched"])
        self.assertEqual(result["bound_edge_vs_inferred_front"][0]["mismatched_ids"], 1)


if __name__ == "__main__":
    unittest.main()
