"""Regression tests for binding beam FND cards to their own TIME curve."""
import hashlib
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from geostar_beam_history import read_history


DECK = b"""
C* Units = 2
EGROUP, 1 BEAM3D
CSMATRIX, 3, 0, 1 0 0 &
0 1 0 &
0 0 1 &
0 0 0
ND, 1, -200, 0, 0
ND, 2, -100, 0, 0
ND, 3,    0, 0, 0
ND, 4, -100, 0, 5
EL, 1, CR 1, 3 1 2 4 0 0
EL, 2, CR 1, 3 2 3 4 0 0
ACTSET CS 3
DND, 3, UX, 0, 3, 1, UY, UZ, RX, RY, RZ
ACTSET LC 1
ACTSET CS 0
ACTSET TC 1
FND, 1, FX 100
ACTSET TC 2
FND, 1, FY -2
FND, 1, MZ 50
CURDEF,TIME,1,1,0,0,4,1
CURDEF,TIME,2,1,0,0,0.1,1,4,1
TIMES, 0, 4, 0.05
NL_AUTOSTEP, 1, 1e-8 0.4 5
NL_CONTROL, 0 1 0 0
A_NONLINEAR, S 1 1 20 0.001
"""


class GeoStarBeamHistoryTest(unittest.TestCase):
    def test_separate_ramp_and_plateau_and_signed_units(self):
        result = read_history(DECK, [0.05, 2])
        self.assertEqual(result["chain_nodes"], [3, 2, 1])
        self.assertEqual(result["orientation_nodes"], [4])
        self.assertEqual(result["tip_xyz_m"], (-2, 0, 0))
        self.assertEqual(result["deck_sha256"], hashlib.sha256(DECK).hexdigest())
        samples = {row["time_s"]: row for row in result["samples"]}
        self.assertEqual(set(samples), {0, 0.05, 0.1, 2, 4})
        self.assertAlmostEqual(samples[0.05]["force_N"][0], 12.2583125)
        self.assertAlmostEqual(samples[0.05]["force_N"][1], -9.80665)
        self.assertAlmostEqual(samples[2]["force_N"][0], 490.3325)
        self.assertAlmostEqual(samples[2]["force_N"][1], -19.6133)
        self.assertAlmostEqual(samples[2]["moment_Nm"][2], 4.903325)
        self.assertEqual(samples[4]["force_N"][1], samples[0.1]["force_N"][1])

    def test_reject_non_global_and_missing_or_truncated_curve(self):
        for text, pattern in (
            (DECK.replace(b"CS 0", b"CS 5"), "global CS 0"),
            (DECK.replace(b"ACTSET TC 1", b"ACTSET TC 7"), "missing time curve"),
            (DECK.replace(b"0.1,1,4,1", b"0.1,1,3,1"), "does not cover"),
            (DECK.replace(b"0.1,1,4,1", b"0,1,4,1"), "strictly increasing"),
            (DECK.replace(b"0,0,0.1,1,4,1", b"0,0,0.1,1,4"), "multiplier table"),
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(ValueError, pattern):
                    read_history(text)

    def test_reject_wrong_units_unsupported_cards_and_joint_mismatch(self):
        for text, pattern in (
            (DECK.replace(b"Units = 2", b"Units = 0"), "Units=2"),
            (DECK + b"\nPRESSURE, 1, 300\n", "outside the verified"),
            (DECK.replace(b"FND, 1, FY", b"FND, 2, FY"), "one loaded joint"),
            (DECK.replace(b"3 1 2 4", b"3 1 2 3"), "distinct from"),
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(ValueError, pattern):
                    read_history(text)
        with self.assertRaisesRegex(ValueError, "inside the saved range"):
            read_history(DECK, [4.1])


if __name__ == "__main__":
    unittest.main()
