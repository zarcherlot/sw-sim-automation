import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))

import shell_series


class ShellSeriesGates(unittest.TestCase):
    def evaluate(self, stresses, stress_tol=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "source.sldprt"
            model.write_bytes(b"neutral shell-series control")
            spec = {"model":str(model),"model_sha256":hashlib.sha256(model.read_bytes()).hexdigest(),
                    "mesh_mm":[8,5,3],"thickness_mm":[1,0.5],"mesh_rel_tol":0.03,"balance_rel_tol":0.005}
            if stress_tol is not None:
                spec["stress_rel_tol"] = stress_tol
            source = root / "spec.json"
            source.write_text(json.dumps(spec),encoding="utf-8")
            def level(tool, folder, base, thickness, size, index, wait_seconds):
                slot = spec["mesh_mm"].index(size)
                return {"mesh_mm":size,"thickness_mm":thickness,"nodes":(slot+1)*20,"elements":(slot+1)*10,
                        "tip_along_gravity_mm":1+0.001*slot,"top_von_MPa":stresses[slot],
                        "bottom_von_MPa":stresses[slot],"force_residual_ratio":0.001}
            with patch.object(shell_series,"run_level",side_effect=level):
                status = shell_series.execute(source,root/"series",root/"unused",0)
            summary = json.loads((root/"series/summary.json").read_text(encoding="utf-8"))
            return status, summary

    def test_default_stops_on_displacement_and_balance(self):
        code, data = self.evaluate([10,8,7.9])
        self.assertEqual(code,0)
        self.assertEqual([row["mesh_mm"] for row in data["levels"]],[8,5,5])
        self.assertIsNone(data["primary_stress_change_passed"])

    def test_requested_stress_refines_then_uses_common_alt_mesh(self):
        code, data = self.evaluate([10,8,7.9],0.05)
        self.assertEqual(code,0)
        self.assertTrue(data["primary_stress_change_passed"])
        self.assertEqual([row["mesh_mm"] for row in data["levels"]],[8,5,3,3])

    def test_missing_face_stress_cannot_pass_requested_gate(self):
        code, data = self.evaluate([None,None,None],0.05)
        self.assertEqual(code,3)
        self.assertTrue(data["primary_displacement_converged"])
        self.assertFalse(data["primary_stress_change_passed"])
        self.assertFalse(data["primary_requested_metrics_passed"])

    def test_zero_stress_on_both_levels_has_zero_change(self):
        code, data = self.evaluate([0,0,0],0.05)
        self.assertEqual(code,0)
        self.assertEqual(data["levels"][1]["top_von_MPa_relative_change"],0)

    def test_nonpositive_optional_tolerance_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Stress tolerance"):
            self.evaluate([10,8,7.9],0)

    def test_actual_solver_uses_the_reported_fisol_code(self):
        with tempfile.TemporaryDirectory() as path:
            folder = Path(path)
            self.assertIsNone(shell_series.actual_solver(folder))
            out = folder / "study.OUT"
            out.write_text("SOLVER TYPE ... (ISOL) = 5\n"
                           "SOLVER TYPE ACTUALLY USED ... (FISOL) = 2\n"
                           " EQ. 2, ITERATIVE SOLVER\n EQ. 5, INTEL DIRECT SPARSE SOLVER\n",
                           encoding="utf-8")
            info = shell_series.actual_solver(folder)
            self.assertEqual((info["fisol"],info["name"]), (2,"ITERATIVE SOLVER"))


if __name__ == "__main__":
    unittest.main()
