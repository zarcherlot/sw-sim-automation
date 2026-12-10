"""Exercise fatigue provenance and known rainflow damage."""

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from fatigue_spectrum import calculate


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FatigueSpectrum(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.history = self.root / "stress.csv"
        self.receipt = self.root / "receipt.json"
        self.identity = dict(geometry_sha256="ab" * 32, stress_component="SX",
                             region=dict(frame="model_global", bounds_m={"X": [0.045, 0.055]}))
        self.source = dict(schema_version=1, physical_checks_passed=True, method="direct_signed_history",
                           **self.identity)
        self.request = dict(
            mode="constant_amplitude", repeat_blocks=1000,
            history_source=dict(receipt=self.receipt.name, description="Signed axial stress at midspan", **self.identity),
            sn_curve=dict(reference_stress_ratio=-1, source="Qualification table",
                          amplitude_MPa_cycles=[[5, 1e7], [10, 1e6], [20, 1e5]]),
            mean_stress=dict(method="fully_reversed", tolerance_MPa=1e-8),
            criterion=dict(damage_limit=.002, source="Qualification threshold"),
        )
        self.write_history([-10, 10, -10])

    def write_history(self, values):
        self.history.write_text("time_s,stress_MPa\n" + "".join(f"{i},{value}\n" for i, value in enumerate(values)),
                                encoding="ascii")
        self.source["history_sha256"] = digest(self.history)

    def run_case(self):
        self.receipt.write_text(json.dumps(self.source), encoding="utf-8")
        self.request["history_source"]["sha256"] = digest(self.receipt)
        return calculate(self.history, digest(self.history), self.request, self.root)

    def proportional(self):
        self.write_history([-10, 10, -5, 5, -10])
        loads = self.root / "load.csv"
        loads.write_text("time_s,load_factor\n0,-1\n1,1\n2,-0.5\n3,0.5\n4,-1\n", encoding="ascii")
        self.source.update(method="proportional_linear_elastic",
                           proportional=dict(reference_stress_MPa=10, field_tolerance_MPa=.001,
                                             load_history=dict(path=loads.name, sha256=digest(loads))))
        for name, stress in (("positive_field", 10), ("negative_field", -10)):
            path = self.root / (name + ".csv")
            path.write_text(f"node,x_m,y_m,z_m,SX_MPa\n1,.05,0,0,{stress}\n2,.06,0,0,90\n", encoding="ascii")
            self.source["proportional"][name] = dict(path=path.name, sha256=digest(path))
        self.request["mode"] = "variable_amplitude"
        return loads

    def test_constant_amplitude_verified_direct_history(self):
        result = self.run_case()
        self.assertTrue(result["passed"])
        self.assertAlmostEqual(result["damage"], .001)

    def test_variable_amplitude_verified_proportional_history(self):
        self.proportional()
        result = self.run_case()
        self.assertTrue(result["passed"])
        self.assertAlmostEqual(result["damage"], .0011)

    def test_failed_physical_verification_with_matching_hash(self):
        self.source["physical_checks_passed"] = False
        with self.assertRaisesRegex(ValueError, "not passed physical verification"):
            self.run_case()

    def test_receipt_for_different_history(self):
        self.source["history_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "does not match its source receipt"):
            self.run_case()

    def test_request_must_approve_same_geometry_region_and_signed_component(self):
        for key, value in (("geometry_sha256", "ff" * 32), ("region", {"id": "other"}),
                           ("stress_component", "SY")):
            with self.subTest(key=key):
                original = self.source[key]
                self.source[key] = value
                with self.assertRaisesRegex(ValueError, "approved geometry, signed component or region"):
                    self.run_case()
                self.source[key] = original

    def test_proportional_reconstruction_rejects_rehashed_changes_to_factor_or_time(self):
        loads = self.proportional()
        original = loads.read_text(encoding="ascii")
        for replacement in ("2,-0.6", "2.1,-0.5"):
            with self.subTest(replacement=replacement):
                loads.write_text(original.replace("2,-0.5", replacement), encoding="ascii")
                self.source["proportional"]["load_history"]["sha256"] = digest(loads)
                with self.assertRaisesRegex(ValueError, "load factors and sample times"):
                    self.run_case()

    def test_proportional_reference_field_digest_and_signed_value(self):
        self.proportional()
        reference = self.source["proportional"]["negative_field"]
        path = self.root / reference["path"]
        path.write_text("node,x_m,y_m,z_m,SX_MPa\n1,.05,0,0,10\n", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "approved fingerprint differs"):
            self.run_case()
        reference["sha256"] = digest(path)
        with self.assertRaisesRegex(ValueError, "signed stress does not verify"):
            self.run_case()


if __name__ == "__main__":
    unittest.main()
