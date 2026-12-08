import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ccx_thermal_history import audit


NODES = {
    1: (0, 0, 0), 2: (1, 0, 0), 3: (0, 1, 0), 4: (0, 0, 1),
    5: (0.5, 0, 0), 6: (0.5, 0.5, 0), 7: (0, 0.5, 0),
    8: (0, 0, 0.5), 9: (0.5, 0, 0.5), 10: (0, 0.5, 0.5),
}
DECK = """*NODE,NSET=ALL
{nodes}
*ELEMENT,TYPE=C3D10
1,1,2,3,4,5,6,7,8,9,10
*NSET,NSET=SUPPORT
1,2,3
*INITIAL CONDITIONS,TYPE=TEMPERATURE
ALL,25
*AMPLITUDE,NAME=RAMP,TIME=TOTAL TIME
0,.125,1,1
*STEP,NLGEOM
*STATIC,DIRECT
.5,1
*TEMPERATURE,AMPLITUDE=RAMP
ALL,200
*END STEP
""".format(nodes="\n".join(",".join(map(str, (n, *p))) for n, p in NODES.items()))
STA = """SUMMARY OF JOB INFORMATION
  STEP      INC     ATT  ITRS     TOT TIME     STEP TIME      INC TIME
     1          1     1     2  .50  .50  .50
     1          2     1     2  1.0  1.0  .50
"""


def record(node, values):
    return f" -1{node:10d}" + "".join(f"{x:12.5E}" for x in values)


def result_block(increment, time, field, components, values):
    return [f"    1PSTEP  1 {increment} 1", f"  100CL  101 {time:.5E}",
            f" -4 {field}", *(f" -5 {label}" for label in components),
            *(record(n, values(n)) for n in NODES), " -3"]


def frd(temperature=200, endpoint_stress=True, order=tuple(NODES)):
    output = ["    2C", *(record(n, xyz) for n, xyz in NODES.items()), " -3", "    3C",
              " -1         1    6    0    1", " -2" + "".join(f"{n:10d}" for n in order), " -3"]
    for inc, time, temp, sx in [(1, 0.5, 112.5, -8), (2, 1, temperature, -6)]:
        output += result_block(inc, time, "NDTEMP", ["T"], lambda _: (temp,))
        if inc == 1 or endpoint_stress:
            output += result_block(inc, time, "STRESS", ["SXX", "SYY", "SZZ", "SXY", "SYZ", "SZX"],
                                   lambda node: (sx if node in (1, 3) else sx+1, 0, 0, 0, 0, 0))
    return "\n".join(output) + "\n"


class ThermalHistoryTests(unittest.TestCase):
    def replay(self, fields, deck=DECK, sta=STA):
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory)/name for name in ("mesh.inp", "heat.sta", "heat.frd")]
            for path, text in zip(paths, (deck, sta, fields), strict=True):
                path.write_text(text, encoding="ascii")
            return audit(*paths, temperature_unit="degF", stress_unit="psi")

    def test_end_and_history_are_distinct_at_measured_temperatures(self):
        row = self.replay(frd())
        self.assertEqual(row["initial_temperature"], 25)
        self.assertEqual(row["endpoint"]["temperature"]["from_deck"], 200)
        self.assertEqual(row["endpoint"]["temperature"]["minimum"], 200)
        self.assertEqual(row["endpoint"]["signed_SX"]["minimum"], -6)
        self.assertEqual(row["history_minimum"]["signed_SX"]["minimum"], -8)
        self.assertEqual(row["history_minimum"]["temperature"]["from_deck"], 112.5)
        self.assertEqual(row["history_minimum"]["time_s"], 0.5)
        self.assertEqual(row["history_minimum"]["signed_SX"]["node_id_at_minimum"], 1)
        self.assertEqual(row["history_minimum"]["signed_SX"]["nodes_tied_at_print_precision"], 2)

    def test_a_redefined_temperature_set_is_rejected(self):
        deck = DECK.replace("NSET=SUPPORT", "NSET=ALL")
        with self.assertRaisesRegex(ValueError, "temperature node set"):
            self.replay(frd(), deck=deck)

    def test_temperature_must_be_checked_against_the_amplitude(self):
        with self.assertRaisesRegex(ValueError, "temperature disagrees"):
            self.replay(frd(temperature=199))

    def test_sx_must_be_saved_at_the_endpoint(self):
        with self.assertRaisesRegex(ValueError, "both NDTEMP and STRESS"):
            self.replay(frd(endpoint_stress=False))

    def test_element_connectivity_is_order_sensitive(self):
        with self.assertRaisesRegex(ValueError, "element 1 differs"):
            self.replay(frd(order=(2,1,3,4,5,6,7,8,9,10)))

    def test_terminal_interpolation_uses_exact_deck_time(self):
        exact = 0.99999999
        deck = DECK.replace("0,.125,1,1", f"0,.125,{exact},1").replace(".5,1\n", f".5,{exact}\n")
        out = self.replay(frd(), deck=deck)
        self.assertEqual(out["endpoint"]["time_s"], exact)
        self.assertEqual(out["endpoint"]["temperature"]["from_deck"], 200)


if __name__ == "__main__":
    unittest.main()
