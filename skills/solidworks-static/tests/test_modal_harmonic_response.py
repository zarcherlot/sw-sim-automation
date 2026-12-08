import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from modal_harmonic_response import reconstruct_sweep, run_sweep


def oscillator(natural=3.3, ratio=.025):
    return {"study_id": "oscillator", "channels": [{"key":"u","unit":"mm"}],
            "modes":[{"omega_rad_s":2*math.pi*natural,"static_contribution":[-2.5]}],
            "damping":{"modal_ratio":ratio},"retained_modes":1,"band_Hz":[0,7.],
            "max_step_Hz":1.,"load_multiplier_Hz":[[0,1],[7,1]]}


class HarmonicSweepTest(unittest.TestCase):
    def test_signed_static_limit_and_narrow_peak_between_samples(self):
        fn, zeta = 3.3, .002
        card = oscillator(fn, zeta)
        card["frequency_samples_Hz"] = {"instrument":[3.,3.5]}
        _, values, data = reconstruct_sweep(card)
        self.assertEqual(values[0,0], -2.5)
        peak = data["bracket_refined_peaks"]["u"]
        self.assertAlmostEqual(peak["frequency_Hz"], fn*math.sqrt(1-2*zeta*zeta), places=7)
        self.assertAlmostEqual(peak["amplitude"], 2.5/(2*zeta*math.sqrt(1-zeta*zeta)), places=8)
        self.assertGreater(peak["imag"], 0)
        self.assertLess(data["frequency_samples"]["instrument"]["peaks"]["u"]["amplitude"], .1*peak["amplitude"])
        self.assertLess(data["uniform_grid"]["peaks"]["u"]["amplitude"], .1*peak["amplitude"])

    def test_rayleigh_coupled_system_signed_interference_and_two_channels(self):
        hz = np.array([1.7, 4.3, 9.])
        omega = 2*np.pi*hz
        # Physical coordinates x = V q. The non-diagonal equations provide the independent oracle.
        V = np.array([[1., .2, -.5], [.05, 1., .3], [.1, -.3, 1.]])
        inv = np.linalg.inv(V)
        modal_mass = np.array([2., .4, 1.])
        M = inv.T @ np.diag(modal_mass) @ inv
        K = inv.T @ np.diag(modal_mass*omega**2) @ inv
        C = .20*M+.0019*K
        force = np.array([120., -35., 200.])
        sensor = np.array([[1.,0., .2], [0., 1., .08]])
        static = ((sensor @ V) * ((V.T @ force)/(modal_mass*omega**2))).T
        card = oscillator()
        card.update(channels=[{"key":"u","unit":"m"},{"key":"v","unit":"m"}], retained_modes=3,
                    damping={"mass_per_s":.20,"stiffness_s":.0019},
                    modes=[{"omega_rad_s":o,"static_contribution":v.tolist()} for o,v in zip(omega,static)],
                    max_step_Hz=.13, load_multiplier_Hz=[[0,.5],[2,1.1],[7,-.4]],
                    frequency_samples_Hz={"observed":[6.19,0.,4.32]})
        _, _, res = reconstruct_sweep(card)
        for idx, f in enumerate(card["frequency_samples_Hz"]["observed"]):
            w = 2*np.pi*f
            gain = np.interp(f, [0,2,7], [.5,1.1,-.4])
            oracle = sensor @ np.linalg.solve(K - w*w*M + 1j*w*C, gain*force)
            for j,key in enumerate(("u","v")):
                actual=res["frequency_samples"]["observed"]["response"][key][idx]
                np.testing.assert_allclose(complex(actual["real"],actual["imag"]),oracle[j], rtol=1e-12, atol=1e-13)
        best = res["bracket_refined_peaks"]
        self.assertGreater(abs(best["u"]["frequency_Hz"]-best["v"]["frequency_Hz"]), 1.)
        self.assertEqual(res["retained_modes"], 3)

    def test_band_edges_load_knot_cutoff_and_unknown_native_samples(self):
        card = oscillator(50.,.04)
        card.update(modes=card["modes"]+[{"omega_rad_s":100*math.pi,"group":"pair"}],
                    load_multiplier_Hz=[[0,0],[2.371,1],[7,0]],max_step_Hz=3.)
        card["modes"][0]["group"]="pair"
        _, _, result = reconstruct_sweep(card)
        self.assertEqual(result["bracket_refined_peaks"]["u"]["frequency_Hz"], 2.371)
        self.assertTrue(result["cutoff"]["cuts_same_group"])
        self.assertEqual(result["frequency_samples"], {})
        for band,expected in (([.4,2.],2.),([4.,6.],4.)):
            c = oscillator()
            c["band_Hz"]=band
            self.assertEqual(reconstruct_sweep(c)[2]["bracket_refined_peaks"]["u"]["frequency_Hz"],expected)

    def test_undamped_pole_scope_and_inactive_channels(self):
        card = oscillator(2., 0.)
        with self.assertRaisesRegex(ValueError,"undamped pole"):
            reconstruct_sweep(card)
        card["band_Hz"] = [3.,6.]
        self.assertTrue(np.isfinite(reconstruct_sweep(card)[1]).all())
        card["band_Hz"] = [0.,7.]
        card["modes"][0]["static_contribution"]=[0.]
        peak = reconstruct_sweep(card)[2]["bracket_refined_peaks"]["u"]
        self.assertEqual(peak["amplitude"],0.)
        self.assertIsNone(peak["phase_deg"])

    def test_tied_modes_preserve_rank_across_machine_roundoff(self):
        card = oscillator()
        first = card["modes"][0]
        first["group"] = "doublet"
        slightly_lower = np.nextafter(np.nextafter(first["omega_rad_s"], 0.), 0.)
        card["modes"].append({"omega_rad_s": slightly_lower, "static_contribution":[500.], "group":"doublet"})
        _, values, report = reconstruct_sweep(card)
        self.assertEqual(values[0,0], -2.5)
        self.assertTrue(report["cutoff"]["cuts_same_group"])
        card["modes"][1]["omega_rad_s"] *= .99
        with self.assertRaisesRegex(ValueError,"sorted"):
            reconstruct_sweep(card)

    def test_input_contract_and_atomic_outputs(self):
        for change in ({"band_Hz":[2.,1.]},{"max_step_Hz":0.},{"load_multiplier_Hz":[[1,1],[7,1]]},
                       {"load_multiplier_Hz":[[0,1],[7,np.nan]]},{"frequency_samples_Hz":{"saved":[7.1]}}):
            with self.subTest(change=change),self.assertRaises(ValueError):
                reconstruct_sweep({**oscillator(),**change})
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=root/"projection.json"; out=root/"run"
            source.write_text(json.dumps(oscillator()),encoding="utf-8")
            result=run_sweep(source,out)
            produced=json.loads(result.read_text(encoding="utf-8"))
            self.assertTrue((out/produced["frequency_response"]["path"]).is_file())
            with self.assertRaises(ValueError):
                run_sweep(source,out)


if __name__=="__main__":
    unittest.main()
