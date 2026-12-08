import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from ccx_nonlinear_history import (
    accepted_increments, bind_probes, bind_weighted_probes, calculate_history, match_accepted_forces,
    frd_nonlinear_vectors, read_history_deck, replay_saved_frd,
)


DECK = """*NODE
1,0,0,0
2,2,0,0
*NSET,NSET=CLAMP
1
*BOUNDARY
CLAMP,1,3,0
*AMPLITUDE, NAME=AXIAL, TIME=TOTAL TIME
0,0,1,1
*AMPLITUDE, NAME=VERTICAL, TIME=TOTAL TIME
0,0,.5,1,1,1
*STEP,NLGEOM
*STATIC
.1,.5,1e-6,.5
*CLOAD,AMPLITUDE=AXIAL
2,1,-4
*CLOAD,AMPLITUDE=VERTICAL
2,2,-2
*END STEP
*STEP,NLGEOM=YES
*STATIC
.1,.5,1e-6,.5
*END STEP
"""

STA = """SUMMARY OF JOB INFORMATION
  STEP      INC     ATT  ITRS     TOT TIME     STEP TIME      INC TIME
     1          1     1     3  .50  .50  .50
     2          1     1U    4  1.0  .50  .50
     2          1     2     3  .75  .25  .25
     2          2     1     3  1.0  .50  .25
"""

DAT = """S T E P 1
INCREMENT 1
displacements (vx,vy,vz) for set TIP and time .50
 2 -.05 -.1 0
forces (fx,fy,fz) for set CLAMP and time .50
 1 2 2 0
S T E P 2
INCREMENT 1
displacements (vx,vy,vz) for set TIP and time .75
 2 -.075 -.15 0
forces (fx,fy,fz) for set CLAMP and time .75
 1 3 2 0
INCREMENT 2
displacements (vx,vy,vz) for set TIP and time 1.0
 2 -.1 -.2 0
forces (fx,fy,fz) for set CLAMP and time 1.0
 1 4 2 0
"""


S6_LOAD = """*CLOAD,AMPLITUDE=DEAD
2,3,5
4,3,5
"""

S6_DECK = f"""*NODE
1,0,0,0
2,2,0,0
3,0,2,0
4,2,2,1
5,1,0,0
6,1,1,0
7,0,1,0
8,2,1,.5
9,1,2,.5
*ELEMENT,TYPE=S6,ELSET=STRIP
10,1,2,3,5,6,7
11,2,4,3,8,9,6
*SHELL SECTION,ELSET=STRIP,MATERIAL=ELASTIC,OFFSET=0
0.1
*NSET,NSET=CLAMP
1,3,7
*BOUNDARY
CLAMP,1,6
*AMPLITUDE, NAME=DEAD, TIME=TOTAL TIME
0,0,.5,.5,1,1
*STEP,NLGEOM
*STATIC
.1,.5,1e-6,.5
{S6_LOAD}*END STEP
*STEP,NLGEOM
*STATIC
.1,.5,1e-6,.5
{S6_LOAD}*END STEP
"""


class NonlinearHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, name, body):
        path = self.root/name
        path.write_text(body, encoding="ascii")
        return path

    def test_total_time_loads_persist_across_steps_and_cutbacks(self):
        deck = read_history_deck(self.write("beam.inp", DECK))
        accepted, cutbacks = accepted_increments(self.write("beam.sta", STA), deck.step_end)
        history = calculate_history(deck, accepted, self.write("beam.dat", DAT), "TIP", "CLAMP", 1., 1.)
        self.assertEqual([row["step"] for row in history], [1,2,2])
        self.assertEqual(len(cutbacks), 1)
        self.assertEqual(history[0]["force_N"], [-2.,-2.,0.])
        self.assertEqual(history[-1]["force_N"], [-4.,-2.,0.])
        self.assertAlmostEqual(history[-1]["work_J"], 0.5)
        self.assertEqual(history[-1]["force_residual_N"], 0.)
        self.assertAlmostEqual(history[-1]["moment_residual_Nm"], 4.6)

    def test_partial_study_and_unsupported_load_cards_are_rejected(self):
        deck = read_history_deck(self.write("beam.inp", DECK))
        with self.assertRaisesRegex(ValueError, "did not reach"):
            accepted_increments(self.write("beam.sta", "\n".join(STA.splitlines()[:-1])), deck.step_end)
        for bad_deck in (DECK.replace("TIME=TOTAL TIME", "TIME=STEP TIME"),
                         DECK.replace("AMPLITUDE=AXIAL", "AMPLITUDE=AXIAL,FOLLOWER"),
                         DECK.replace("2,2,-2", "2,1,-2")):
            with self.subTest(bad_deck=bad_deck), self.assertRaises(ValueError):
                read_history_deck(self.write("bad.inp", bad_deck))

    def test_missing_load_node_and_reaction_scope_are_rejected(self):
        deck = read_history_deck(self.write("beam.inp", DECK))
        accepted, _ = accepted_increments(self.write("beam.sta", STA), deck.step_end)
        broken = self.write("beam.dat", DAT.replace("2 -.1 -.2 0", "1 -.1 -.2 0"))
        with self.assertRaisesRegex(ValueError, "Missing displacement"):
            calculate_history(deck, accepted, broken, "TIP", "CLAMP", 1., 1.)
        broken = self.write("beam.dat", DAT.replace("1 4 2 0", "2 4 2 0"))
        with self.assertRaisesRegex(ValueError, "cover every clamped node"):
            calculate_history(deck, accepted, broken, "TIP", "CLAMP", 1., 1.)


    def test_folded_s6_probes_and_reissued_fixed_loads(self):
        deck = read_history_deck(self.write("strip.inp", S6_DECK))
        self.assertEqual(deck.shell_boundary_nodes, {1,2,3,4,5,7,8,9})
        self.assertEqual(deck.fixed_dofs[1], set(range(1,7)))
        probes = bind_probes(deck, [("A","2000","0","0","UZ"),("B","2000","2000","1000","UZ")], 1000., 1e-6)
        with self.assertRaisesRegex(ValueError, "not an exterior S6 node"):
            bind_probes(deck, [("crease","1000","1000","0","UZ")], 1000., 1e-6)
        dat = []
        for step, inc, t in [(1,1,.50),(2,1,.75),(2,2,1.)]:
            dat.append(f"""S T E P {step}
INCREMENT {inc}
displacements (vx,vy,vz) for set TIP and time {t}
 2 0 0 {2*t}
 4 0 0 {4*t}
forces (fx,fy,fz) for set CLAMP and time {t}
 1 0 0 {-10*t}
 3 0 0 0
 7 0 0 0
total force (fx,fy,fz) for set CLAMP and time {t}
 0 0 {-10*t}
total internal energy for set STRIP and time {t}
 {15*t*t}
""")
        accepted, _ = accepted_increments(self.write("strip.sta", STA), deck.step_end)
        history = calculate_history(deck, accepted, self.write("strip.dat", "".join(dat)), "TIP", "CLAMP",
                                    1., 1., probes, "STRIP")
        matches = match_accepted_forces(history, [5.,7.5,10.], "Z", 1e-6)
        self.assertEqual([(r["step"],r["increment"]) for r in matches], [(1,1),(2,1),(2,2)])
        self.assertEqual(matches[-1]["probe_displacements_mm"], {"A":2000.,"B":4000.})
        self.assertEqual(matches[-1]["force_residual_N"], 0.)
        self.assertEqual(matches[-1]["work_J"], 15.)
        self.assertEqual(matches[-1]["internal_energy_J"], 15.)
        self.assertIsNone(matches[-1]["moment_residual_Nm"])
        with self.assertRaisesRegex(ValueError, "0 matching accepted increments"):
            match_accepted_forces(history, [6.], "Z", 1e-6)
        with self.assertRaisesRegex(ValueError, "2 matching accepted increments"):
            match_accepted_forces(history, [6.], "Z", 2.)

    def test_reissued_load_must_keep_every_original_assignment(self):
        first, _ = S6_DECK.rsplit(S6_LOAD,1)
        for load in (S6_LOAD.replace("4,3,5","4,3,6"),
                     S6_LOAD.replace("4,3,5\n",""),
                     S6_LOAD.replace("AMPLITUDE=DEAD","AMPLITUDE=DEAD,OP=MOD")):
            with self.subTest(load=load), self.assertRaisesRegex(ValueError, "CLOAD"):
                read_history_deck(self.write("changed.inp", first+load+"*END STEP\n"))

    def test_sta_total_and_increment_rounding_are_accounted_for(self):
        stata = """ 1 1 1 4 0.718750E-02 0.718750E-02 0.718750E-02
 1 2 1 4 0.114062E-01 0.114062E-01 0.421875E-02
 1 3 1 6 0.177344E-01 0.177344E-01 0.632812E-02
"""
        accepted, _ = accepted_increments(self.write("rounded.sta", stata), (0.017734375,))
        self.assertEqual(len(accepted), 3)
        bad = self.write("incorrect.sta", stata.replace("0.421875E-02", "0.422875E-02"))
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            accepted_increments(bad, (0.017734375,))

    def test_ascii_frd_keeps_time_when_the_case_and_time_fields_touch(self):
        deck = read_history_deck(self.write("reader.inp", DECK))

        def block(vectors):
            return "".join(f" -1{node:10d}" + "".join(f"{v:12.5E}" for v in vector) + "\n"
                           for node, vector in vectors.items()) + " -3\n"

        raw = "    2C\n" + block(deck.nodes)
        for inc, (case, time) in enumerate(((101, "1.00000E-01"), (201, "10.000000000")), 1):
            raw += f"    1PSTEP {inc} {inc} 1\n  100CL{case:5d}{time:>12}{len(deck.nodes):12d}\n"
            raw += " -4  DISP\n -5  D1\n -5  D2\n -5  D3\n" + block({node: (0., 0., 0.) for node in deck.nodes})

        path = self.write("packed.frd", raw)
        fields = [(identity, time) for identity, time, _, _ in frd_nonlinear_vectors(path, deck, {"DISP"})]
        self.assertEqual(fields, [((1, 1), .1), ((1, 2), 10.)])

    def test_default_ramp_keeps_unsaved_increments_and_replays_weighted_probe(self):
        deck_data = """*NODE
1,0,0,0
2,2,0,0
3,2,2,0
*BOUNDARY
1,1,3
*TIME POINTS,NAME=SAVE
0.25,1
*STEP,NLGEOM
*STATIC
.25,1
*CLOAD
2,3,2
3,3,2
*NODE FILE,TIME POINTS=SAVE
U,RF
*END STEP
"""
        sta_data = """1 1 1 2 .25 .25 .25
1 2 1 2 .50 .50 .25
1 3 1 2 1.0 1.0 .50
"""
        deck = read_history_deck(self.write("solid.inp", deck_data))
        accepted, _ = accepted_increments(self.write("solid.sta", sta_data), deck.step_end)
        loads = calculate_history(deck, accepted, None, "", None, .001, 1.)
        self.assertEqual([row["force_N"][2] for row in loads], [1.,2.,4.])
        request = {"schema_version":1, "probes":[{"name":"B", "component":"UZ",
                   "reference_xyz_mm":[2.,1.,0.], "node_weights":[[2,.5],[3,.5]]}]}
        probes = bind_weighted_probes(deck, self.write("point.json", json.dumps(request)), 1., 1e-9, {})

        def block(rows):
            return "".join(f" -1{i:10d}"+"".join(f"{v:12.5E}" for v in point)+"\n"
                           for i, point in rows.items()) + " -3\n"

        given = "    2C\n" + block(deck.nodes)
        for i, t in ((1,.25),(3,1.)):
            for label, variable, values in (
                ("DISP", "D", {1:(0,0,0), 2:(0,0,t), 3:(0,0,3*t)}),
                ("FORC", "F", {1:(0,0,-4*t), 2:(0,0,2*t), 3:(0,0,2*t)}),
            ):
                given += f"    1PSTEP 1 {i} 1\n  100CL 101 {t}\n -4  {label}\n"
                given += "".join(f" -5  {variable}{j}\n" for j in range(1,4)) + block(values)
        frames = replay_saved_frd(self.write("solid.frd", given), deck, loads, probes, 1., 1., True)
        self.assertEqual([row["increment"] for row in frames], [1,3])
        self.assertEqual([row["probe_displacements_mm"]["B"] for row in frames], [.5,2.])
        self.assertEqual([row["force_residual_N"] for row in frames], [0.,0.])
        self.assertAlmostEqual(frames[-1]["trapezoidal_work_over_saved_fields_J"], .004)
        request["probes"][0]["reference_xyz_mm"][1] = 0.
        with self.assertRaisesRegex(ValueError, "does not reconstruct"):
            bind_weighted_probes(deck, self.write("incorrect.json", json.dumps(request)), 1., 1e-9, {})

        for unsupported in (deck_data + "*STEP,NLGEOM\n*STATIC\n.25,1\n*END STEP\n",
                            deck_data.replace("3,3,2", "*CLOAD,AMPLITUDE=SPECIFIED\n3,3,2")
                            .replace("*STEP,NLGEOM", "*AMPLITUDE, NAME=SPECIFIED, TIME=TOTAL TIME\n0,0,1,1\n*STEP,NLGEOM")):
            with self.assertRaisesRegex(ValueError, "single static step"):
                read_history_deck(self.write("ambiguous.inp", unsupported))


if __name__ == "__main__":
    unittest.main()
