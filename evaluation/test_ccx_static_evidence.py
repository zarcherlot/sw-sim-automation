import sys
import tempfile
import unittest
from pathlib import Path
from struct import pack, unpack

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from ccx_static_evidence import audit, read_deck, read_displacement


DECK = """*NODE
10,0,0,0
20,9.00000501,0,0
30,0,1,0
40,0,0,1
*ELEMENT, TYPE=C3D4
2,10,20,30,40
*NSET, NSET=Base, GENERATE
10,10,1
*MATERIAL, NAME=Isotropic
*ELASTIC
210000,0.3
*STEP
*STATIC
*BOUNDARY
Base,1,3,0
*CLOAD
** node loads on shape: Region A
20,2,-3.
40,1,4.
*END STEP
"""


def vectors(values):
    def row(node, xyz):
        return f" -1{node:10d}" + "".join(f"{v:12.5E}" for v in xyz) + "\n"
    return "".join(row(node, xyz) for node, xyz in values.items()) + " -3\n"


DISP = (" -4  DISP\n -5  D1\n -5  D2\n -5  D3\n"
        + vectors({10: (0, 0, 0), 20: (0.01, -0.02, -0.02), 30: (0, 0, 0), 40: (0, 0, 0)}))


class CalculixEvidenceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.inp = Path(directory.name) / "solid.inp"
        self.frd = Path(directory.name) / "solid.frd"
        self.inp.write_text(DECK, encoding="ascii")

    def write_frd(self, nodes, fields=DISP):
        # The source writer may round to float32 before converting to ASCII.
        coords = {node: tuple(unpack("f", pack("f", v))[0] for v in xyz) for node, xyz in nodes.items()}
        self.frd.write_text("    2C\n" + vectors(coords) + fields, encoding="ascii")

    def test_vector_resultants_and_nodal_magnitude(self):
        deck = read_deck(self.inp)
        self.write_frd(deck.nodes)
        result = audit(deck, read_displacement(self.frd, deck.nodes), "mm", "kN")
        self.assertEqual(result["elements_by_type"], {"C3D4": 1})
        self.assertEqual(result["restrained_nodes_by_dof"], {"1,2,3": 1})
        self.assertEqual(result["cload"]["force_N"], [4000.0, -3000.0, 0.0])
        self.assertEqual(result["cload_groups"]["Region A"], result["cload"])
        self.assertAlmostEqual(result["cload"]["moment_about_model_origin_Nm"][1], 4)
        self.assertAlmostEqual(result["cload"]["moment_about_model_origin_Nm"][2], -3 * deck.nodes[20][0])
        self.assertAlmostEqual(result["displacement"]["whole_model_max_mm"], 0.03)
        self.assertEqual(result["displacement"]["node"], 20)

    def test_matching_ids_are_insufficient_if_geometry_differs(self):
        deck = read_deck(self.inp)
        self.write_frd(dict(deck.nodes) | {40: (0, 0, 1.001)})
        with self.assertRaisesRegex(ValueError, "coordinates differ"):
            read_displacement(self.frd, deck.nodes)

    def test_extra_load_keyword_and_multiple_fields_require_separate_interpretation(self):
        self.inp.write_text(DECK.replace("*END STEP", "*DLOAD\n2,GRAV,1,0,0,-1\n*END STEP"), encoding="ascii")
        with self.assertRaisesRegex(ValueError, "DLOAD"):
            read_deck(self.inp)
        self.inp.write_text(DECK, encoding="ascii")
        self.write_frd(read_deck(self.inp).nodes, DISP + DISP)
        with self.assertRaisesRegex(ValueError, "single saved DISP"):
            read_displacement(self.frd)


if __name__ == "__main__":
    unittest.main()
