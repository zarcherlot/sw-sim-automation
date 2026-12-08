"""Frequency sweeps for a proportional harmonic load or a fully coherent random pressure."""
import csv
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.integrate import quad
from scipy.optimize import minimize_scalar

from modal_ccx import digest, read, require, write
from modal_step_response import cutoff_info, harmonic_compliance, modal_projection


def phasor(value):
    return {"real": float(value.real), "imag": float(value.imag), "amplitude": float(abs(value)),
            "phase_deg": float(np.angle(value, deg=True)) if value != 0 else None}


def sampled_peaks(frequency, response, keys, describe=phasor):
    indices = np.argmax(abs(response), axis=0)
    return {key: {"frequency_Hz": float(frequency[i]), "sample_index": int(i), **describe(response[i, j])}
            for j, (key, i) in enumerate(zip(keys, indices))}


def refined_peaks(frequency, evaluate, keys, describe=phasor):
    """Refine each detected amplitude maximum separately. Retain endpoints and sampled sharp corners."""
    values = evaluate(frequency)
    peaks = {}
    for j, key in enumerate(keys):
        mag = abs(values[:, j])
        best = int(np.argmax(mag))
        best_f, best_value = frequency[best], values[best, j]
        indices = np.flatnonzero((mag[1:-1] > mag[:-2]) & (mag[1:-1] >= mag[2:])) + 1
        brackets = [(frequency[k-1], frequency[k+1]) for k in indices]
        brackets.extend([(frequency[0], frequency[1]), (frequency[-2], frequency[-1])])
        for lo, hi in brackets:
            opt = minimize_scalar(lambda f: -abs(evaluate([f])[0, j]), bounds=(lo, hi), method="bounded",
                                  options={"xatol": 1e-12 * (hi - lo)})
            require(opt.success, f"Peak refinement failed for {key}.")
            candidate = evaluate([opt.x])[0, j]
            if abs(candidate) > abs(best_value):
                best_f, best_value = opt.x, candidate
        peaks[key] = {"frequency_Hz": float(best_f), **describe(best_value)}
    return peaks


def pressure_spectrum(card):
    spec = card.get("pressure_spectrum")
    require(isinstance(spec, dict) and "load_multiplier_Hz" not in card,
            "Supply a pressure_spectrum with physical density ordinates for the random pressure sweep.")
    require(spec.get("sidedness") == "one_sided" and spec.get("spatial_correlation") == "fully_correlated",
            "This scalar pressure transfer requires a one_sided PSD and a fully_correlated pressure field.")
    require(spec.get("unit") in ("Pa^2/Hz", "Pa²/Hz"), "Supply pressure PSD in Pa^2/Hz.")
    reference = spec.get("reference_pressure_Pa")
    require(isinstance(reference, (int, float)) and not isinstance(reference, bool) and
            math.isfinite(reference) and reference > 0,
            "Specify the positive reference pressure in Pa used for the modal projections.")
    return spec, float(reference)


def density_point(value):
    return {"PSD": float(value)}


def band_statistics(evaluate, channels, bounds, knots, poles, damping):
    # Resolve both flanks of a narrow resonance, including one close to a band edge.
    # Quadrature works in Hz on the linearly interpolated input density.
    lo, hi = bounds
    points = set(knots)
    for f, ratio in zip(poles, damping):
        points.add(f)
        width = max(f * ratio, lo - f, f - hi, math.ulp(float(f)))
        reach = max(abs(lo - f), abs(hi - f))
        while width < reach:
            points.update((f - width, f + width))
            width *= 4
    breaks = sorted(x for x in points if lo < x < hi)
    stats = {}
    for j, ch in enumerate(channels):
        integral = quad(lambda f: float(evaluate([f])[0, j]), lo, hi, points=breaks,
                        epsabs=0., epsrel=1e-9, limit=max(100, 2*len(breaks)+32), full_output=True)
        require(len(integral) == 3 and np.isfinite(integral[:2]).all() and integral[0] >= 0,
                f"Band variance quadrature failed for {ch['key']}.")
        variance, error = integral[:2]
        unit = ch["unit"] if ch["unit"].isalpha() else f"({ch['unit']})"
        stats[ch["key"]] = {"PSD_unit": unit+"²/Hz", "variance": variance, "variance_unit": unit+"²",
                            "variance_quadrature_abs_error": error, "RMS": math.sqrt(variance), "RMS_unit": ch["unit"]}
    return stats


def reconstruct_sweep(card, *, random_pressure=False):
    keys, omega, contributions, ratios = modal_projection(card, "frequency_Hz")
    bounds = np.asarray(card["band_Hz"], dtype=float)
    step = float(card["max_step_Hz"])
    require(bounds.shape == (2,) and np.isfinite(bounds).all() and 0 <= bounds[0] < bounds[1],
            "Specify an increasing, nonnegative frequency band in Hz.")
    require(math.isfinite(step) and step > 0, "The search grid spacing must be positive and finite.")
    lo, hi = bounds
    if random_pressure:
        spectrum, reference = pressure_spectrum(card)
        curve = np.asarray(spectrum.get("points"), dtype=float)
        describe = density_point
    else:
        require("pressure_spectrum" not in card, "Select the pressure-psd action for a random pressure spectrum.")
        curve = np.asarray(card["load_multiplier_Hz"], dtype=float)
        describe = phasor
    require(curve.ndim == 2 and curve.shape[1] == 2 and len(curve) >= 2 and np.isfinite(curve).all(),
            "Supply at least two finite frequency/ordinate pairs.")
    knots, gains = curve.T
    if random_pressure:
        require(np.all(gains >= 0), "Pressure PSD ordinates must be nonnegative.")
    require(0 <= knots[0] <= lo and knots[-1] >= hi and np.all(np.diff(knots) > 0),
            "The increasing load curve must cover the operating band.")

    n = len(ratios)
    hz = omega[:n] / (2 * np.pi)
    active = np.any(contributions != 0, axis=1)
    internal_knots = knots[(knots > lo) & (knots < hi)]
    if np.all(np.interp(np.r_[lo, internal_knots, hi], knots, gains) == 0):
        active[:] = False
    require(not np.any(active & (ratios == 0) & (hz >= lo) & (hz <= hi)),
            "A participating undamped pole is in the band; its steady-state limit needs separate treatment.")
    poles, damping, weights = hz[active], ratios[active], contributions[active]

    def evaluate(frequency):
        frequency = np.asarray(frequency, dtype=float)
        out = np.empty((len(frequency), len(keys)), dtype=float if random_pressure else complex)
        for start in range(0, len(frequency), 512):
            f = frequency[start:start+512]
            compliance = harmonic_compliance(f[:, None] / poles, damping)
            transfer = compliance @ weights
            if random_pressure:
                transfer = abs(transfer / reference)**2
            out[start:start+len(f)] = transfer * np.interp(f, knots, gains)[:, None]
        require(np.isfinite(out).all(), "Nonfinite frequency response.")
        return out

    grid = np.linspace(lo, hi, max(1, math.ceil((hi - lo) / step)) + 1)
    values = evaluate(grid)
    # Seed narrow resonances and slope changes, even when a coarse uniform grid misses the crest.
    resonance = poles * np.sqrt(np.maximum(0., 1 - 2 * damping**2))
    seeds = np.r_[internal_knots, poles, resonance, poles * (1 - damping), poles * (1 + damping)]
    search = np.unique(np.r_[grid, seeds[(seeds > lo) & (seeds < hi)]])
    samples = {}
    for label, points in card.get("frequency_samples_Hz", {}).items():
        f = np.asarray(points, dtype=float)
        require(isinstance(label, str) and label.strip() and f.ndim == 1 and f.size and np.isfinite(f).all()
                and np.all((f >= lo) & (f <= hi)), "Each named sample list needs frequencies in the band.")
        y = evaluate(f)
        samples[label] = {"frequency_Hz": f.tolist(), "peaks": sampled_peaks(f, y, keys, describe),
                          "response": {key: [describe(z) for z in y[:, j]] for j, key in enumerate(keys)}}

    result = {"study_id": card["study_id"],
              "channels": card["channels"], "band_Hz": bounds.tolist(), "retained_modes": n,
              "natural_frequency_Hz": hz.tolist(), "damping": card["damping"], "damping_ratios": ratios.tolist(),
              "cutoff": cutoff_info(card["modes"], n, omega),
              "uniform_grid": {"count": len(grid), "step_Hz": float((hi-lo)/(len(grid)-1)),
                               "peaks": sampled_peaks(grid, values, keys, describe)},
              "bracket_refined_peaks": refined_peaks(search, evaluate, keys, describe),
              "frequency_samples": samples}
    if random_pressure:
        result.update(method="one-sided response auto-PSD from a single fully coherent pressure",
                      pressure_spectrum={**spectrum, "points": curve.tolist()},
                      band_statistics=band_statistics(evaluate, card["channels"], bounds, internal_knots, poles, damping))
    else:
        result.update(method="independent steady-state modal frequency sweep", load_multiplier_Hz=curve.tolist(),
                      phasor_convention="Im(response * exp(i 2 pi f t)); amplitudes are zero-to-peak")
    return grid, values, result


def run_sweep(path, output, *, random_pressure=False):
    path, output = Path(path), Path(output)
    require(not output.exists(), f"Choose a new output directory: {output}")
    before = digest(path)
    grid, values, result = reconstruct_sweep(read(path), random_pressure=random_pressure)
    require(digest(path) == before, "The modal projection card changed during the sweep.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".modal-sweep-") as temporary:
        export = Path(temporary) / "result"
        export.mkdir()
        curve = export / ("pressure-psd.csv" if random_pressure else "frequency-response.csv")
        report = "pressure-psd.json" if random_pressure else "harmonic-response.json"
        with curve.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            if random_pressure:
                stats = result["band_statistics"]
                writer.writerow(["frequency_Hz", "pressure_PSD_Pa2_per_Hz",
                                 *(f"{k}_PSD [{v['PSD_unit']}]" for k, v in stats.items())])
                knots, gains = np.asarray(result["pressure_spectrum"]["points"]).T
                writer.writerows(zip(grid, np.interp(grid, knots, gains), *values.T))
            else:
                writer.writerow(["frequency_Hz", "load_multiplier",
                                 *(f"{c['key']}_{part}" for c in result["channels"] for part in ("real", "imag", "amplitude"))])
                knots, gains = np.asarray(result["load_multiplier_Hz"]).T
                for f, gain, row in zip(grid, np.interp(grid, knots, gains), values):
                    writer.writerow([f, gain, *(v for z in row for v in (float(z.real), float(z.imag), float(abs(z))))])
        write(export / report, {**result, "input_sha256": before,
              "frequency_response": {"path": curve.name, "sha256": digest(curve)}})
        export.rename(output)
    return output / report
