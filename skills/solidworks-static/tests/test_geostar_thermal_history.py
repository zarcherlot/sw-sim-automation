"""Exercise parsing, Kelvin conversion and native selection gates."""
import copy
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from geostar_thermal_history import read_history


DECK=b"""C* Units = 2
 EGROUP, 1 SHELL3 , 0, 0, 0, 0,
 ND, 41, 0 0 0
 ND, 9, 1 0 0
 ND, 19, 0 1 0
 ND, 22, 1 1 0
 EL, 80, RG 1, 3 41 9 19 0 0 0 0 -1 0
 EL, 66, RG 1, 3 9 22 19 0 0 0 0 -1 0
 ACTSET LC 1
 ACTSET TC 3
 NTND, 41, 0
 NTND, 19, 0
 ACTSET TC 6
 NTND, 9, 26.85
 NTND, 22, 26.85
 INITIAL TEMP 41 41 1 273.15
 INITIAL TEMP 9 9 1 273.15
 INITIAL TEMP 19 19 1 273.15
 INITIAL TEMP 22 22 1 273.15
 CURDEF,TIME,3,1,0,1,2,1
 CURDEF,TIME,6,1,0,0.9105,1,1
 CURDEF,TIME,6,3,2,0.9105
 TIMES, 0 2 0.25
 TREF, -273.15
 TOFFSET, 273.15
 A_THERMAL, T
 """
NODES=b"id,x_m,y_m,z_m\n9,0.01,0,0\n19,0,0.01,0\n22,0.01,0.01,0\n41,0,0,0\n"
ELEMENTS=b"id,n1,n2,n3\n66,9,19,22\n80,19,9,41\n"
CURVES=[{"curve_id":3,"name":"Left wall","node_ids":[41,19]},
        {"curve_id":6,"name":"Right wall","node_ids":[9,22]}]


class GeoStarThermalHistoryTest(unittest.TestCase):
    def parse(self, deck=DECK, nodes=NODES, elems=ELEMENTS, curves=None):
        hashes={n:hashlib.sha256(p).hexdigest() for n,p in
                (("deck",deck),("nodes",nodes),("elements",elems))}
        return read_history(deck,nodes,elems,{"sha256":hashes,"curves":CURVES if curves is None else curves})

    def test_kelvin_multiplier_and_indexed_continuation(self):
        result=self.parse()
        self.assertEqual(result["mesh"]["nodes"],4)
        self.assertEqual(result["initial_C_range"],[0.,0.])
        self.assertEqual(result["time_s"],{"start":0.,"end":2.,"increment":.25})
        curve=result["boundaries"][1]
        self.assertEqual(curve["name"],"Right wall")
        self.assertEqual(curve["time_factors"],[(0.,.9105),(1.,1.),(2.,.9105)])
        for (time,temp), expected in zip(curve["time_temperature_C"],[0,26.85,0],strict=True):
            self.assertAlmostEqual(temp,expected)
        self.assertEqual(result["boundaries"][0]["time_temperature_C"],[(0.,0.),(2.,0.)])

    def test_wrong_fingerprint(self):
        with self.assertRaisesRegex(ValueError,"digest"):
            read_history(DECK,NODES,ELEMENTS,{"sha256":{},"curves":CURVES})

    def test_converted_coordinates_are_checked(self):
        with self.assertRaisesRegex(ValueError,"coordinates"):
            self.parse(nodes=NODES.replace(b"9,0.01,0,0",b"9,0.1,0,0"))

    def test_connectivity_is_checked(self):
        with self.assertRaisesRegex(ValueError,"connectivity"):
            self.parse(elems=ELEMENTS.replace(b"66,9,19,22",b"66,9,19,41"))

    def test_misbinding_or_unknown_assignment(self):
        curves=copy.deepcopy(CURVES)
        curves[0]["node_ids"]=[22,9]
        with self.assertRaisesRegex(ValueError,"binding"):
            self.parse(curves=curves)
        with self.assertRaisesRegex(ValueError,"lacks"):
            self.parse(curves=CURVES[:1])

    def test_bad_increments_or_offset(self):
        with self.assertRaisesRegex(ValueError,"fragment index"):
            self.parse(deck=DECK.replace(b"CURDEF,TIME,6,3",b"CURDEF,TIME,6,4"))
        with self.assertRaisesRegex(ValueError,"coverage"):
            self.parse(deck=DECK.replace(b",3,2,0.9105",b",3,1.9,0.9105"))
        with self.assertRaisesRegex(ValueError,"offset"):
            self.parse(deck=DECK.replace(b"TOFFSET, 273.15",b"TOFFSET, 0"))

    def test_unsupported_and_duplicate_input(self):
        with self.assertRaisesRegex(ValueError,"Unsupported card FND"):
            self.parse(deck=DECK.replace(b" TIMES,",b" FND, 9, FX, 1\n TIMES,"))
        with self.assertRaisesRegex(ValueError,"multiply prescribed"):
            self.parse(deck=DECK.replace(b" NTND, 22, 26.85",b" NTND, 9, 26.85"))


if __name__=="__main__":
    unittest.main()
