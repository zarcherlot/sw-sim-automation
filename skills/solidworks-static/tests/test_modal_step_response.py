import copy
import csv
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
from scipy.linalg import expm

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from modal_step_response import reconstruct, run_card


def oscillator():
    return {
        "study_id": "fixture", "initial_state": "at_rest", "channels": [{"key": "u", "unit": "mm"}],
        "modes": [{"omega_rad_s": 5.0, "static_contribution": [-2.5]}],
        "retained_modes": 1, "time_step_s": 0.01, "duration_s": 1.2,
        "load_multiplier": [[0, 1], [2, 1]], "damping": {"modal_ratio": 0.03}
    }


class ModalStepResponseTest(unittest.TestCase):
    def test_against_matrix_exponential_and_time_refinement(self):
        for ratio in (0, 0.03, 1, 2):
            with self.subTest(ratio=ratio):
                card = oscillator()
                card["damping"] = {"modal_ratio": ratio}
                system = np.array([[0, 1, 0], [-25, -10 * ratio, 25], [0, 0, 0]])
                checkpoints = np.arange(13) / 10
                exact = np.array([-2.5 * expm(system * t)[0, 2] for t in checkpoints])
                errors = []
                for dt in (0.025, 0.00625):
                    card["time_step_s"] = dt
                    times, values, result = reconstruct(card)
                    indexes = np.rint(checkpoints / dt).astype(int)
                    np.testing.assert_allclose(times[indexes], checkpoints, atol=1e-15)
                    errors.append(np.max(abs(values[indexes, 0] - exact)))
                    self.assertEqual(values[0, 0], 0)
                    self.assertLess(values[1, 0], 0)
                    self.assertAlmostEqual(result["signed_projected_static_equilibrium"]["u"], -2.5)
                self.assertLess(errors[1], 0.08 * errors[0])
                self.assertLess(errors[1], 0.002)

    def test_rayleigh_is_evaluated_per_angular_frequency(self):
        card = oscillator()
        card["modes"].append({"omega_rad_s": 20, "static_contribution": [0.4]})
        card["retained_modes"] = 2
        card["damping"] = {"mass_per_s": 0.2, "stiffness_s": 0.004}
        times, rayleigh, result = reconstruct(card)
        expected = np.zeros_like(rayleigh)
        for mode, ratio in zip(card["modes"], (0.03, 0.045)):
            other = {**card, "modes": [mode], "retained_modes": 1, "damping": {"modal_ratio": ratio}}
            expected += reconstruct(other)[1]
        np.testing.assert_allclose(rayleigh, expected, atol=3e-14)
        np.testing.assert_allclose(result["damping_ratios"], [0.03, 0.045])
        np.testing.assert_allclose(result["frequency_Hz"], np.array([5, 20]) / (2 * np.pi))
        self.assertEqual(len(times), 121)

    def test_unspecified_saved_step_numbering_and_window_clipping(self):
        card = oscillator()
        settings = {"first": 2, "last": 139, "increment": 13, "step_one_at": "unknown"}
        card["saved_steps"] = settings
        times, values, both = reconstruct(card)
        for origin, first in (("zero", 1), ("dt", 2)):
            indexes = np.arange(first, len(times), 13)
            sample = both["saved_step_one_at"][origin]
            peak = indexes[np.argmax(abs(values[indexes, 0]))]
            self.assertEqual(sample["samples"], len(indexes))
            self.assertEqual(sample["first_integration_index"], first)
            self.assertEqual(sample["last_integration_index"], indexes[-1])
            self.assertEqual(sample["peaks"]["u"]["time_s"], times[peak])
            self.assertEqual(sample["peaks"]["u"]["signed"], values[peak, 0])
            configured = {**card, "saved_steps": {**settings, "step_one_at": origin}}
            self.assertEqual(reconstruct(configured)[2]["saved_step_one_at"], {origin: sample})
        card["saved_steps"].update(first=129, step_one_at="dt")
        self.assertEqual(reconstruct(card)[2]["saved_step_one_at"]["dt"], {"samples": 0, "peaks": {}})
        settings.update(first=2, last=17, increment=6, step_one_at="dt")
        self.assertEqual(reconstruct(card)[2]["saved_step_one_at"]["dt"]["last_integration_index"], 14)

    def test_complete_doublet_is_rotation_invariant_and_incomplete_doublet_is_not(self):
        def doublet(angle, keep):
            q = np.array([[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]])
            force = np.array([1., 2.])
            card = oscillator()
            card["channels"] = [{"key": "x", "unit": "mm"}, {"key": "y", "unit": "mm"}]
            card["modes"] = [{"omega_rad_s": 5, "static_contribution": (v * (v @ force) / 25).tolist(),
                              "group": "transverse doublet"} for v in q.T]
            card["retained_modes"] = keep
            return reconstruct(card)
        x, rotated = doublet(0, 2), doublet(0.72, 2)
        np.testing.assert_allclose(x[1], rotated[1], atol=1e-14)
        self.assertIsNone(x[2]["cutoff"]["cuts_same_group"])
        x, rotated = doublet(0, 1), doublet(0.72, 1)
        self.assertTrue(x[2]["cutoff"]["cuts_same_group"])
        self.assertGreater(np.max(abs(x[1] - rotated[1])), 0.01)
        card = oscillator()
        card["modes"].append({"omega_rad_s": 5.000001})
        self.assertIsNone(reconstruct(card)[2]["cutoff"]["cuts_same_group"])
        card["modes"][1]["omega_rad_s"] = 5
        self.assertTrue(reconstruct(card)[2]["cutoff"]["cuts_same_group"])

    def test_curve_check_covers_first_segment_and_interpolated_end(self):
        for curve in ([[0, 0], [1, 1], [2, 1]], [[0, 1], [1, 1], [2, 0]], [[0, 1], [1.1, 1]]):
            with self.subTest(curve=curve), self.assertRaises(ValueError):
                reconstruct({**oscillator(), "load_multiplier": curve})
        reconstruct({**oscillator(), "load_multiplier": [[0, 1], [1.2, 1], [2, 0]]})

    def test_rejects_unsupported_or_inconsistent_mode_cards(self):
        cards = []
        for field, value in (("damping", {"modal_ratio": -0.1}), ("damping", {"ratio": 0.1}),
                             ("damping", {"mass_per_s": -1, "stiffness_s": 0.1}),
                             ("initial_state", "preloaded"), ("time_step_s", 0.07), ("retained_modes", 2),
                             ("modes", [{"omega_rad_s": 0, "static_contribution": [1]}]),
                             ("modes", [{"omega_rad_s": 1, "static_contribution": [1, 2]}])):
            cards.append({**oscillator(), field: value})
        for card in cards:
            with self.subTest(card=card), self.assertRaises(ValueError):
                reconstruct(card)

    def test_hashed_full_history_and_rejection_before_output(self):
        from modal_ccx import digest
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "input.json"
            card = oscillator()
            malformed = copy.deepcopy(card)
            malformed["load_multiplier"][0][1] = 0
            path.write_text(json.dumps(malformed), encoding="utf-8")
            with self.assertRaises(ValueError):
                run_card(path, root / "bad")
            self.assertFalse((root / "bad").exists())
            path.write_text(json.dumps(card), encoding="utf-8")
            output = root / "independent"
            payload = json.loads(run_card(path, output).read_text(encoding="utf-8"))
            self.assertEqual(payload["input_sha256"], digest(path))
            history = output / payload["history"]["path"]
            self.assertEqual(payload["history"]["sha256"], digest(history))
            with history.open(newline="", encoding="utf-8") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 121)
            self.assertEqual(set(rows[0]), {"time_s", "u"})
            with self.assertRaises(ValueError):
                run_card(path, output)


class ModalCurveResponseTest(unittest.TestCase):
    def test_exact_reads_include_load_knots_between_newmark_steps(self):
        card = oscillator()
        a, b, c = .019, .041, .073
        times = np.array([.13, 0, b, .064, c, .137, .13, 1.2])
        card.update(load_multiplier=[[0, 0], [a, 0], [b, 1], [c, 0], [2, 0]],
                    damping={"modal_ratio": 0}, exact_curve_times_s=times.tolist())
        # Superpose ramp responses; the triangular pulse lies wholly inside the first 0.1 s step.
        expected = np.zeros_like(times)
        rise, fall = 1 / (b-a), -1 / (c-b)
        for start, change in ((a, rise), (b, fall-rise), (c, -fall)):
            u = np.maximum(times-start, 0)
            expected += -2.5 * change * (u - np.sin(5*u)/5)
        for step in (.1, .01):
            card["time_step_s"] = step
            _, history, report = reconstruct(card, tabulated=True)
            if step == .1:
                self.assertTrue(np.all(history == 0))
            sampled = report["exact_curve_samples"]
            self.assertEqual(sampled["time_s"], times.tolist())
            np.testing.assert_allclose(sampled["signed_values"]["u"], expected, atol=3e-14)

    def test_exact_multichannel_rayleigh_critical_and_overdamped_modes(self):
        card = oscillator()
        times = np.array([0., .001, .23, .59, 1.2])
        weights = np.array([[-2.5, 1.2], [.4, -.9]])
        card.update(channels=[{"key": "u", "unit": "mm"}, {"key": "s", "unit": "MPa"}],
                    modes=[{"omega_rad_s": w, "static_contribution": v.tolist()} for w, v in zip((5, 10), weights)],
                    damping={"mass_per_s": 0, "stiffness_s": .4}, retained_modes=2,
                    exact_curve_times_s=times.tolist())
        samples = reconstruct(card, tabulated=True)[2]["exact_curve_samples"]
        critical = 1 - (1+5*times)*np.exp(-5*times)
        slow, fast = -10*(2-np.sqrt(3)), -10*(2+np.sqrt(3))
        overdamped = 1 + (fast*np.exp(slow*times) - slow*np.exp(fast*times))/(slow-fast)
        expected = np.column_stack((critical, overdamped)) @ weights
        for j, key in enumerate(("u", "s")):
            np.testing.assert_allclose(samples["signed_values"][key], expected[:, j], atol=3e-14)
        self.assertNotIn("exact_curve_samples", reconstruct(oscillator(), tabulated=True)[2])
        for bad in ([], [[0]], [-.1], [1.3], [np.nan], [np.inf]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                reconstruct({**card, "exact_curve_times_s": bad}, tabulated=True)
        with self.assertRaises(ValueError):
            reconstruct(card)

    def test_piecewise_linear_signed_load_from_rest_against_exact_propagation(self):
        card = oscillator()
        knots = np.array([[0, .4], [.137, -.8], [.41, 1.2], [.83, -.1], [1.4, .3]])
        card["load_multiplier"] = knots.tolist()
        # Independent exact solution on each linear segment: states are q, v, load, load slope.
        matrix = np.array([[0, 1, 0, 0], [-25, -.3, 25, 0], [0, 0, 0, 1], [0, 0, 0, 0]])
        checks = np.arange(13) / 10
        boundaries = np.unique(np.r_[checks, knots[1:-1, 0]])
        state = np.array([0., 0., knots[0, 1], 0.])
        reference = {0.: 0.}
        for left, right in zip(boundaries[:-1], boundaries[1:]):
            segment = np.searchsorted(knots[:, 0], left, side="right") - 1
            width, change = knots[segment + 1] - knots[segment]
            state[3] = change / width
            state = expm(matrix * (right - left)) @ state
            reference[right] = -2.5 * state[0]
        exact = np.array([reference[t] for t in checks])
        errors = []
        for dt in (.02, .005):
            card["time_step_s"] = dt
            times, history, report = reconstruct(card, tabulated=True)
            idx = np.rint(checks / dt).astype(int)
            errors.append(max(abs(history[idx, 0] - exact)))
            self.assertEqual(report["integration"]["initial_acceleration_normalized"], [10.])
            self.assertEqual(report["load_table"]["end_s"], 1.4)
            self.assertAlmostEqual(report["load_table"]["multiplier_at_study_end"], np.interp(1.2, *knots.T))
            self.assertEqual(len(times), round(1.2 / dt) + 1)
            self.assertEqual(report["signed_static_response_at_unit_multiplier"], {"u": -2.5})
        self.assertLess(errors[1], errors[0] / 5)
        self.assertLess(errors[1], .001)

    def test_closed_windows_and_field_step_origins(self):
        card = oscillator()
        card["load_multiplier"] = [[0, 0], [.37, -1], [1.2, 1.5]]
        card["saved_steps"] = {"first": 1, "last": 21, "increment": 10, "step_one_at": "unknown"}
        card["windows_s"] = {"edge": [.2, .21], "late": [.7, 1.2], "between": [.201, .209]}
        t, values, result = reconstruct(card, tabulated=True)
        for name, indices in (("edge", [20, 21]), ("late", np.arange(70, 121)), ("between", [])):
            item = result["windows"][name]["full_grid"]
            self.assertEqual(item["samples"], len(indices))
            if len(indices):
                y = values[indices, 0]
                peak = item["peaks"]["u"]
                for typ, func in (("minimum", np.argmin), ("maximum", np.argmax)):
                    idx = indices[func(y)]
                    self.assertEqual(peak[typ], {"integration_index": idx, "time_s": t[idx], "signed": values[idx, 0]})
                self.assertEqual(peak["signed"], y[np.argmax(abs(y))])
        edge = result["windows"]["edge"]["saved_step_one_at"]
        self.assertEqual(edge["zero"]["peaks"]["u"]["integration_index"], 20)
        self.assertEqual(edge["dt"]["peaks"]["u"]["integration_index"], 21)
        self.assertEqual(result["windows"]["late"]["saved_step_one_at"]["dt"], {"samples": 0, "peaks": {}})

    def test_phase_coherent_fourier_solution_and_extremum_bound(self):
        card = oscillator()
        spec = {"fundamental_Hz": .5, "mean_multiplier": .4,
                "harmonics": [{"order": 1, "sin": .8, "cos": -.45}], "phase_samples": 16}
        card["periodic_reference"] = spec
        # Single harmonic extrema are exact from the two real coefficient equations of motion.
        r = np.pi / 5
        a, b = 1 - r*r, 2*.03*r
        sine, cosine = -2.5 * np.linalg.solve([[a, -b], [b, a]], [.8, -.45])
        mean = -.4 * 2.5
        amplitude = np.hypot(sine, cosine)
        for count in (16, 256):
            spec["phase_samples"] = count
            _, _, result = reconstruct(card, tabulated=True)
            ref = result["periodic_reference"]
            self.assertEqual(ref["status"], "computed")
            self.assertAlmostEqual(ref["max_abs_multiplier_difference_at_table_knots"], 1.05)
            peak = ref["phase_grid_peaks"]["u"]
            for which, exact in (("maximum", mean + amplitude), ("minimum", mean - amplitude)):
                self.assertLessEqual(abs(peak[which] - exact), peak["continuous_extremum_error_bound"] + 1e-14)
                clock = peak["phase_time_at_" + ("max" if which == "maximum" else "min") + "_s"]
                self.assertAlmostEqual(peak[which], mean + sine * np.sin(np.pi * clock) + cosine * np.cos(np.pi * clock))
            self.assertAlmostEqual(peak["continuous_extremum_error_bound"], amplitude * (2*np.pi/count)**2 / 8)

    def test_undamped_resonance_keeps_finite_history_and_flags_steady_state(self):
        card = oscillator()
        card["damping"] = {"modal_ratio": 0}
        card["periodic_reference"] = {"fundamental_Hz": 5/(2*np.pi), "harmonics": [{"order": 1, "sin": 1}],
                                      "phase_samples": 40}
        card["load_multiplier"] = [[float(t), float(np.sin(5*t))] for t in np.linspace(0, 1.2, 61)]
        _, history, report = reconstruct(card, tabulated=True)
        self.assertGreater(np.max(abs(history)), 1.)
        ref = report["periodic_reference"]
        self.assertEqual(ref["status"], "asymptotic_response_unverified")
        self.assertEqual(ref["undamped_contributing_ranks"], [1])
        self.assertNotIn("phase_grid_peaks", ref)
        card["modes"][0]["static_contribution"] = [0.]
        zero = reconstruct(card, tabulated=True)[2]["periodic_reference"]["phase_grid_peaks"]["u"]
        self.assertEqual(zero["abs_peak"], 0.)

    def test_constant_limit_and_invalid_curve_cards(self):
        card = oscillator()
        t, y, _ = reconstruct(card)
        ct, cy, _ = reconstruct(card, tabulated=True)
        np.testing.assert_array_equal((t, y[:, 0]), (ct, cy[:, 0]))
        for bad in ([[0, 1], [.8, 0]], [[0, 1], [.5, 0], [.5, 1], [2, 1]], [[0, 0], [2, np.nan]]):
            with self.subTest(curve=bad), self.assertRaises(ValueError):
                reconstruct({**card, "load_multiplier": bad}, tabulated=True)
        for interval in ([-.1, 1], [.5, .4], [1, 1.21]):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                reconstruct({**card, "windows_s": {"bad": interval}}, tabulated=True)
        harmonic = {"order": 3, "sin": 1}
        for harmonics, count in (([harmonic, harmonic], 64), ([harmonic], 6)):
            with self.subTest(harmonics=harmonics, count=count), self.assertRaises(ValueError):
                reconstruct({**card, "periodic_reference": {"fundamental_Hz": 1, "harmonics": harmonics,
                                                             "phase_samples": count}}, tabulated=True)


if __name__ == "__main__":
    unittest.main()
