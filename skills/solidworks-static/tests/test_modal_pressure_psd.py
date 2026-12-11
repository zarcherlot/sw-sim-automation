import csv
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
from scipy.integrate import quad

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from modal_harmonic_response import reconstruct_sweep, run_sweep


def card(natural_Hz=2.8, ratio=.015):
    return {"study_id": "pressure oscillator", "channels": [{"key": "u", "unit": "mm"}],
            "modes": [{"omega_rad_s": 2*math.pi*natural_Hz, "static_contribution": [-3.]}],
            "retained_modes": 1, "damping": {"modal_ratio": ratio}, "band_Hz": [0., 6.],
            "max_step_Hz": 1., "pressure_spectrum": {"reference_pressure_Pa": 2., "sidedness": "one_sided",
            "spatial_correlation": "fully_correlated", "unit": "Pa^2/Hz", "points": [[0., 4.], [8., 4.]]}}


def sdof_primitive(r, z):
    """Primitive of 1 / ((1-r²)² + (2*z*r)²), zero at r=0."""
    b = math.sqrt(1-z*z)
    return (math.log(((r+b)**2+z*z)/((r-b)**2+z*z))/(8*b)
            + (math.atan((r+b)/z)+math.atan((r-b)/z))/(4*z))


class PressurePSDTest(unittest.TestCase):
    def test_white_density_closed_form_peak_and_finite_band_rms(self):
        fn, z = 2.8, .001
        c = card(fn, z)
        c["frequency_samples_Hz"] = {"measured": [3.1, 2.6]}
        grid, psd, report = reconstruct_sweep(c, random_pressure=True)
        peak = report["bracket_refined_peaks"]["u"]
        self.assertAlmostEqual(peak["frequency_Hz"], fn*math.sqrt(1-2*z*z), places=7)
        expected = 9/(4*z*z*(1-z*z))
        np.testing.assert_allclose(peak["PSD"], expected, rtol=1e-10)
        np.testing.assert_allclose(psd[:,0], 9/((1-(grid/fn)**2)**2+(2*z*grid/fn)**2), rtol=1e-12)
        stats = report["band_statistics"]["u"]
        self.assertEqual(stats["PSD_unit"], "mm²/Hz")
        self.assertEqual(stats["RMS_unit"], "mm")
        np.testing.assert_allclose(stats["variance"], 9*fn*sdof_primitive(6/fn,z), rtol=1e-10)
        np.testing.assert_allclose(stats["RMS"]**2, stats["variance"], rtol=1e-14)
        self.assertLess(report["frequency_samples"]["measured"]["peaks"]["u"]["PSD"], .01*peak["PSD"])
        self.assertLess(report["uniform_grid"]["peaks"]["u"]["PSD"], .01*peak["PSD"])

    def test_colored_input_straight_density_interpolation_and_pressure_scaling(self):
        c = card(30., .03)
        c["pressure_spectrum"]["points"] = [[0,0],[1.75,8.],[6,0.]]
        c["band_Hz"] = [.5,5.]
        c["frequency_samples_Hz"] = {"specified": [1.,3.5,1.75]}
        _, _, report = reconstruct_sweep(c, random_pressure=True)
        def oracle(f):
            density = 8*f/1.75 if f <= 1.75 else 8*(6-f)/(6-1.75)
            return density*2.25/((1-(f/30)**2)**2+(.06*f/30)**2)
        samples = report["frequency_samples"]["specified"]
        np.testing.assert_allclose([v["PSD"] for v in samples["response"]["u"]],
                                   [oracle(f) for f in samples["frequency_Hz"]], rtol=1e-13)
        self.assertEqual(report["bracket_refined_peaks"]["u"]["frequency_Hz"], 1.75)
        variance = quad(oracle,.5,5,points=[1.75])[0]
        self.assertAlmostEqual(report["band_statistics"]["u"]["variance"],variance,places=11)
        c["pressure_spectrum"]["reference_pressure_Pa"] *= 10
        c["modes"][0]["static_contribution"][0] *= 10
        rescaled = reconstruct_sweep(c, random_pressure=True)[2]
        self.assertAlmostEqual(rescaled["band_statistics"]["u"]["variance"],variance,places=11)

    def test_cross_terms_cancellation_and_Rayleigh_channels(self):
        c = card(3.,.04)
        c["channels"].append({"key":"v","unit":"m/s"})
        c["modes"][0]["static_contribution"] = [-3.,2.]
        c["modes"].append({"omega_rad_s":6*math.pi,"static_contribution":[3.,2.]})
        c["retained_modes"] = 2
        c["damping"] = {"mass_per_s":.21,"stiffness_s":.001}
        grid, psd, report = reconstruct_sweep(c, random_pressure=True)
        z = (.21/(6*math.pi)+.001*6*math.pi)/2
        denominator = (1 - (grid / 3)**2)**2 + (2 * z * grid / 3)**2
        # Cancellation is limited by roundoff in the modal transfer before it is squared.
        roundoff = 32 * np.finfo(psd.dtype).eps
        uncancelled_u_psd = 36 / denominator
        np.testing.assert_allclose(psd[:, 0] / uncancelled_u_psd, 0., rtol=0., atol=roundoff**2)
        uncancelled_u_rms = 1.5 * report["band_statistics"]["v"]["RMS"]
        self.assertAlmostEqual(report["band_statistics"]["u"]["RMS"], 0., delta=roundoff * uncancelled_u_rms)
        np.testing.assert_allclose(psd[:, 1], 16 / denominator)
        self.assertEqual(report["band_statistics"]["v"]["PSD_unit"], "(m/s)²/Hz")

    def test_band_edge_zero_input_and_undamped_pole(self):
        for band,edge in (([0.,.7],.7),([3.,4.],3.)):
            c = card(1.)
            c["band_Hz"] = band
            self.assertEqual(reconstruct_sweep(c,random_pressure=True)[2]["bracket_refined_peaks"]["u"]["frequency_Hz"],edge)
        c = card(2.,0.)
        with self.assertRaisesRegex(ValueError,"undamped pole"):
            reconstruct_sweep(c,random_pressure=True)
        c["pressure_spectrum"]["points"] = [[0.,0.],[6.,0.]]
        result = reconstruct_sweep(c,random_pressure=True)[2]
        self.assertEqual(result["band_statistics"]["u"]["variance"],0.)

    def test_density_contract_and_csv(self):
        invalid = ({"unit":"Pa/sqrt(Hz)"},{"sidedness":"two_sided"},{"spatial_correlation":"uncorrelated"},
                   {"reference_pressure_Pa":0.},{"points":[[0,1],[6,-1]]},{"points":[[1,2],[6,2]]})
        for change in invalid:
            c = card(); c["pressure_spectrum"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                reconstruct_sweep(c,random_pressure=True)
        c = card(); c["load_multiplier_Hz"]=[[0,1],[6,1]]
        with self.assertRaises(ValueError):
            reconstruct_sweep(c,random_pressure=True)
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); source=root/"card.json"; out=root/"response"
            source.write_text(json.dumps(card()),encoding="utf-8")
            result=json.loads(run_sweep(source,out,random_pressure=True).read_text(encoding="utf-8"))
            with (out/result["frequency_response"]["path"]).open(encoding="utf-8",newline="") as f:
                rows=list(csv.DictReader(f))
            self.assertEqual(len(rows),result["uniform_grid"]["count"])
            self.assertEqual(float(rows[0]["u_PSD [mm²/Hz]"]),9.)
            with self.assertRaises(ValueError):
                run_sweep(source,out,random_pressure=True)


if __name__ == "__main__":
    unittest.main()
