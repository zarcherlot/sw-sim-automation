"""Regression for column preload, the supported end conditions, and result provenance."""

from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from math import pi
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/beam_buckling.py"
spec = spec_from_file_location("beam_buckling", SCRIPT)
beam = module_from_spec(spec)
spec.loader.exec_module(beam)


def column(anchor, loaded, segments=20):
    return dict(schema_version=1, mesh_source="constructed_line",
                stations_m=[4.0*(i/segments)**1.2 for i in range(segments+1)],
                young_pa=71e9, area_m2=0.002, weak_inertia_m4=3e-7, strong_inertia_m4=8e-7,
                anchor_bending=anchor, loaded_end_bending=loaded,
                anchor_axially_fixed=True, loaded_end_axially_free=True, reference_axial_force_N=-75)


class BeamBuckling(unittest.TestCase):
    def test_four_characteristics_refine_on_a_nonuniform_mesh(self):
        roots = {
            ("pinned", "pinned"): pi,
            ("fixed", "free"): pi/2,
            ("fixed", "fixed"): 2*pi,
            ("fixed", "pinned"): 4.493409457909064,
        }
        for end_conditions, root in roots.items():
            with self.subTest(end_conditions=end_conditions):
                coarse, fine = (beam.solve(column(*end_conditions, segments)) for segments in (10, 20))
                expected = 71e9*3e-7*(root/4)**2
                difference = abs(fine["critical_weak_axis_load_N"] - expected)
                self.assertLess(difference, abs(coarse["critical_weak_axis_load_N"]-expected))
                self.assertLess(difference/expected, 4e-5)
                self.assertAlmostEqual(fine["analytical"]["first_positive_beta"], root, places=12)
                self.assertGreater(fine["analytical"]["shape_MAC"], 0.999)
                self.assertAlmostEqual(fine["critical_strong_axis_load_N"]/fine["critical_weak_axis_load_N"], 8/3)
                start, finish = fine["nodal_values"][0], fine["nodal_values"][-1]
                self.assertEqual(start[1], 0)
                self.assertEqual(start[2], 0)
                if end_conditions[0] == "fixed":
                    self.assertEqual(start[3], 0)
                if end_conditions[1] != "free":
                    self.assertEqual(finish[2], 0)
                if end_conditions[1] == "fixed":
                    self.assertEqual(finish[3], 0)

    def test_load_scaling_and_axial_release(self):
        request = column("fixed", "pinned")
        baseline = beam.solve(request)
        doubled = beam.solve(dict(request, reference_axial_force_N=-150))
        force = request["reference_axial_force_N"]
        expected_displacement = 4*force/(request["young_pa"]*request["area_m2"])
        preload = baseline["preload"]
        self.assertAlmostEqual(preload["anchor_reaction_N"], -force, places=9)
        self.assertAlmostEqual(preload["end_displacement_m"], expected_displacement, places=14)
        self.assertTrue(all(abs(f - force) < 1e-9 for f in preload["member_force_tension_positive_N"]))
        self.assertAlmostEqual(doubled["first_weak_axis_positive_factor"]*2/
                               baseline["first_weak_axis_positive_factor"], 1.0, places=11)
        self.assertAlmostEqual(doubled["critical_weak_axis_load_N"]/baseline["critical_weak_axis_load_N"],
                               1.0, places=11)
        for update in ({"loaded_end_axially_free": False}, {"reference_axial_force_N": 75},
                       {"stations_m": [0.0, 1.0, 1.0]}, {"anchor_bending": "free"},
                       {"anchor_axially_fixed": False}, {"weak_inertia_m4": 1e-5}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                beam.solve(dict(request, **update))

    def test_pins_can_have_zero_displacement_at_every_node_on_one_element(self):
        model = beam.solve(column("pinned", "pinned", 1))
        self.assertEqual([row[2] for row in model["nodal_values"]], [0, 0])
        self.assertGreater(model["analytical"]["shape_MAC"], 0.99)
        self.assertGreater(model["critical_weak_axis_load_N"], 0)
        with self.assertRaisesRegex(ValueError, "no free bending"):
            beam.solve(column("fixed", "fixed", 1))

    def test_cli_records_and_pins_inputs(self):
        with TemporaryDirectory() as tmp:
            request, result = Path(tmp)/"request.json", Path(tmp)/"result.json"
            data = json.dumps(column("fixed", "free")).encode()
            request.write_bytes(data)
            fingerprint = sha256(data).hexdigest()
            command = [sys.executable, "-B", str(SCRIPT), str(request), str(result), "--input-sha256"]
            failed = subprocess.run([*command, "00"*32], capture_output=True, check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertFalse(result.exists())
            subprocess.run([*command, fingerprint], check=True, capture_output=True)
            recorded = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(recorded["mesh_source"], "constructed_line")
            self.assertEqual(recorded["input_sha256"], fingerprint)
            self.assertGreater(recorded["critical_weak_axis_load_N"], 0)
            previous = result.read_bytes()
            failed = subprocess.run([*command, fingerprint], capture_output=True, check=False)
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual(result.read_bytes(), previous)


if __name__ == "__main__":
    unittest.main()
