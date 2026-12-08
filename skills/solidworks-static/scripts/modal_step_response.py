"""Reconstruct a step or a tabulated load on an independently verified linear modal basis."""
import csv
from functools import lru_cache
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from modal_ccx import digest, read, require, write


def positive_integer(value, name):
    require(type(value) is int and value > 0, f"{name} must be a positive integer.")
    return value


def load_curve(points, duration):
    curve = np.asarray(points, dtype=float)
    require(curve.ndim == 2 and curve.shape[1] == 2 and len(curve) >= 2,
            "The load curve needs time and multiplier pairs covering the integration window.")
    times, factors = curve.T
    require(np.isfinite(curve).all() and times[0] == 0 and times[-1] >= duration
            and np.all(np.diff(times) > 0), "Supply a finite, increasing curve from zero through the end time.")
    return times, factors


def unit_step(points, duration):
    times, factors = load_curve(points, duration)
    require(np.all(factors[times <= duration] == 1) and np.interp(duration, times, factors) == 1,
            "The linearly interpolated multiplier must stay at one from time zero through the end time.")


def damping_ratios(law, omega):
    if set(law) == {"modal_ratio"}:
        ratios = np.full_like(omega, float(law["modal_ratio"]))
    else:
        require(set(law) == {"mass_per_s", "stiffness_s"},
                "Specify a uniform modal ratio or both Rayleigh coefficients.")
        mass, stiffness = float(law["mass_per_s"]), float(law["stiffness_s"])
        require(np.isfinite([mass, stiffness]).all() and min(mass, stiffness) >= 0,
                "This reconstruction requires finite nonnegative Rayleigh coefficients.")
        ratios = (mass / omega + stiffness * omega) / 2
    require(np.isfinite(ratios).all() and np.all(ratios >= 0), "Invalid modal damping.")
    return ratios


def modal_projection(card, axis_key):
    channels = card["channels"]
    keys = [c["key"] for c in channels]
    require(isinstance(card["study_id"], str) and card["study_id"].strip(), "A study ID is required.")
    require(keys and all(isinstance(k, str) and k.strip() for k in keys)
            and len(keys) == len(set(keys)) and axis_key not in keys,
            f"Specify unique, nonempty signal keys, separate from {axis_key}.")
    require(all(isinstance(c["unit"], str) and c["unit"].strip() for c in channels), "Every signal needs a unit.")
    modes = card["modes"]
    n = positive_integer(card["retained_modes"], "Retained mode count")
    require(n <= len(modes), "The modal basis is too short.")
    frequencies = np.asarray([mode["omega_rad_s"] for mode in modes], dtype=float)
    # Analytically equal frequencies can differ by a few rounding units. Preserve the supplied basis order.
    require(frequencies.shape == (len(modes),) and np.isfinite(frequencies).all()
            and np.all(frequencies > 0)
            and np.all(np.diff(frequencies) >= -4 * np.finfo(float).eps * frequencies[:-1]),
            "Supply sorted, positive angular frequencies in rad/s.")
    contributions = np.asarray([m["static_contribution"] for m in modes[:n]], dtype=float)
    require(contributions.shape == (n, len(keys)) and np.isfinite(contributions).all(),
            "Each retained mode needs one signed, finite static contribution per channel.")
    return keys, frequencies, contributions, damping_ratios(card["damping"], frequencies[:n])


def harmonic_compliance(frequency_ratio, ratios):
    return 1 / (1 - frequency_ratio ** 2 + 2j * ratios * frequency_ratio)


def cutoff_info(modes, retained, omega):
    info = {"last_retained_rank": retained, "omega_rad_s": float(omega[retained - 1])}
    if retained == len(modes):
        return {**info, "evidence": "no_next_mode_supplied", "cuts_same_group": None}
    left, right = modes[retained - 1], modes[retained]
    a, b = left.get("group"), right.get("group")
    if a and b and a == b:
        cut, why = True, "same_supplied_shape_group"
    elif omega[retained] == omega[retained - 1]:
        cut, why = True, "equal_supplied_frequencies"
    elif a and b:
        cut, why = False, "distinct_supplied_shape_groups"
    else:
        cut, why = None, "shape_group_unclassified"
    return {**info, "next_rank": retained + 1, "next_omega_rad_s": float(omega[retained]),
            "fractional_frequency_gap": float(omega[retained] / omega[retained - 1] - 1),
            "group_labels": [a, b], "cuts_same_group": cut, "evidence": why}


def output_grids(settings, last_index):
    first = positive_integer(settings["first"], "First saved step")
    last = positive_integer(settings["last"], "Last saved step")
    stride = positive_integer(settings["increment"], "Save increment")
    require(last >= first, "Last saved step precedes the first.")
    origin = settings["step_one_at"]
    require(origin in ("zero", "dt", "unknown"), "Choose zero, dt, or unknown for step_one_at.")
    grids = {}
    for label in (("zero", "dt") if origin == "unknown" else (origin,)):
        offset = int(label == "zero")
        end = min(last - offset, last_index)
        grids[label] = np.arange(first - offset, end + 1, stride, dtype=int)
    return grids


def peak_samples(values, times, indexes, keys, *, signed_extrema=False):
    if not len(indexes):
        return {"samples": 0, "peaks": {}}
    sampled = values[indexes]
    local = np.argmax(np.abs(sampled), axis=0)
    peaks = {}
    for channel, key in enumerate(keys):
        index = int(indexes[local[channel]])
        signed = float(values[index, channel])
        peaks[key] = {"integration_index": index, "time_s": float(times[index]),
                      "signed": signed, "magnitude": abs(signed)}
        if signed_extrema:
            for name, find in (("minimum", np.argmin), ("maximum", np.argmax)):
                idx = int(indexes[find(sampled[:, channel])])
                peaks[key][name] = {"integration_index": idx, "time_s": float(times[idx]),
                                    "signed": float(values[idx, channel])}
    return {"samples": len(indexes), "first_integration_index": int(indexes[0]),
            "last_integration_index": int(indexes[-1]), "peaks": peaks}


def window_samples(windows, values, times, duration, grids, keys):
    require(isinstance(windows, dict), "windows_s must map names to closed time intervals.")
    result = {}
    for name, interval in windows.items():
        bounds = np.asarray(interval, dtype=float)
        require(isinstance(name, str) and name.strip() and bounds.shape == (2,) and np.isfinite(bounds).all()
                and 0 <= bounds[0] <= bounds[1] <= duration, "A window must lie within the study duration.")
        lo, hi = bounds
        # Endpoints on the time grid may differ by one ULP after multiplication by dt.
        mask = (times >= np.nextafter(lo, -np.inf)) & (times <= np.nextafter(hi, np.inf))
        result[name] = {"requested_s": bounds.tolist(),
                        "full_grid": peak_samples(values, times, np.flatnonzero(mask), keys, signed_extrema=True),
                        "saved_step_one_at": {label: peak_samples(values, times, ids[mask[ids]], keys, signed_extrema=True)
                                              for label, ids in grids.items()}}
    return result


def periodic_reference(spec, curve, omega, ratios, contributions, keys):
    """Asymptotic response to a separately declared Fourier load with a common time origin."""
    hz = float(spec["fundamental_Hz"])
    mean = float(spec.get("mean_multiplier", 0))
    require(np.isfinite([hz, mean]).all() and hz > 0, "Use a positive fundamental in Hz and a finite mean.")
    harmonics = {}
    for row in spec["harmonics"]:
        order = positive_integer(row["order"], "Harmonic order")
        coef = complex(float(row["sin"]), float(row.get("cos", 0)))
        require(order not in harmonics and np.isfinite(coef), "Supply one finite sine/cosine pair per order.")
        harmonics[order] = coef
    count = positive_integer(spec["phase_samples"], "Phase sample count")
    require(harmonics and count > 2 * max(harmonics), "The phase grid must resolve the highest declared order.")
    knot_times, knot_values = curve
    fundamental = 2 * np.pi * hz
    knot_load = np.full_like(knot_times, mean)
    for order, coef in harmonics.items():
        knot_load += np.imag(coef * np.exp(1j * order * fundamental * knot_times))
    require(np.isfinite(knot_load).all(), "Nonfinite Fourier load at the table knots.")
    info = {"load_definition": spec, "knot_comparison_span_s": [float(knot_times[0]), float(knot_times[-1])],
            "max_abs_multiplier_difference_at_table_knots": float(np.max(np.abs(knot_load - knot_values)))}
    active = np.any(contributions != 0, axis=1)
    undamped = np.flatnonzero(active & (ratios == 0))
    if len(undamped) and (mean != 0 or any(harmonics.values())):
        return {**info, "status": "asymptotic_response_unverified",
                "undamped_contributing_ranks": (undamped + 1).tolist()}

    phase = 2 * np.pi * np.arange(count) / count
    base = mean * contributions.sum(axis=0)
    signal = np.broadcast_to(base, (count, len(keys))).copy()
    curvature_bound = np.zeros(len(keys))
    for order, coef in harmonics.items():
        if coef == 0:
            continue
        frequency_ratio = order * fundamental / omega[active]
        compliance = harmonic_compliance(frequency_ratio, ratios[active])
        amplitude = (coef * compliance) @ contributions[active]
        signal += np.imag(np.exp(1j * order * phase[:, None]) * amplitude)
        curvature_bound += order ** 2 * np.abs(amplitude)
    require(np.isfinite(signal).all() and np.isfinite(curvature_bound).all(), "Nonfinite periodic response.")
    peaks = {}
    for i, key in enumerate(keys):
        y = signal[:, i]
        low, high = int(np.argmin(y)), int(np.argmax(y))
        # Between adjacent samples the linear interpolation error is bounded by max|y''| * dphase²/8.
        peaks[key] = {"minimum": float(y[low]), "maximum": float(y[high]), "abs_peak": float(np.max(abs(y))),
                      "phase_time_at_min_s": low / count / hz, "phase_time_at_max_s": high / count / hz,
                      "continuous_extremum_error_bound": float(curvature_bound[i] * (2 * np.pi / count) ** 2 / 8)}
    return {**info, "status": "computed", "period_s": 1 / hz, "phase_grid_peaks": peaks}


def exact_curve_samples(requested, duration, curve, omega, ratios, contributions, keys):
    """Propagate the saved affine load from rest to the requested physical times."""
    from scipy.linalg import expm

    times = np.asarray(requested, dtype=float)
    require(times.ndim == 1 and times.size > 0 and np.isfinite(times).all()
            and times.min() >= 0 and times.max() <= duration,
            "exact_curve_times_s must list finite sample times within the study.")
    unique, inverse = np.unique(times, return_inverse=True)
    knots, factors = curve
    events = np.union1d(knots[knots <= unique[-1]], unique)
    loads = np.interp(events, knots, factors)

    # On normalized interval 0 <= tau <= 1 the state is [q, qdot/omega, p, delta_p].
    # Its oscillator rows scale with physical interval length. dp/dtau = delta_p.
    system = np.zeros((len(omega), 4, 4))
    system[:, 0, 1] = omega
    system[:, 1, 0] = -omega
    system[:, 1, 1] = -2 * ratios * omega
    system[:, 1, 2] = omega

    @lru_cache(maxsize=64)
    def transition(width):
        interval = width * system
        interval[:, 2, 3] = 1
        return expm(interval)[:, :2, :]

    state = np.zeros((len(omega), 4))
    samples = np.empty((len(unique), len(keys)))
    start = 0
    for row, stop in enumerate(np.searchsorted(events, unique)):
        for i in range(start, stop):
            state[:, 2] = loads[i]
            state[:, 3] = loads[i + 1] - loads[i]
            state[:, :2] = (transition(events[i + 1] - events[i]) @ state[:, :, None])[:, :, 0]
        samples[row] = state[:, 0] @ contributions
        start = stop
    require(np.isfinite(samples).all(), "Nonfinite response at an exact-curve sample.")
    return {"method": "matrix exponential on each piecewise-linear load interval from rest",
            "time_s": times.tolist(), "signed_values": {key: samples[inverse, j].tolist() for j, key in enumerate(keys)}}


def reconstruct(card, *, tabulated=False):
    """Return times, signed channel histories and sample-specific peak summaries."""
    channels = card["channels"]
    keys, frequencies, contributions, ratios = modal_projection(card, "time_s")
    require(card.get("initial_state") == "at_rest",
            "This reconstruction requires explicitly verified zero initial displacement and velocity.")
    dt, duration = float(card["time_step_s"]), float(card["duration_s"])
    require(np.isfinite([dt, duration]).all() and min(dt, duration) > 0, "Use positive finite times in seconds.")
    steps = round(duration / dt)
    require(steps >= 1 and math.isclose(steps * dt, duration, rel_tol=2e-13, abs_tol=0),
            "The duration must be an integer number of time steps.")
    times = np.arange(steps + 1) * dt
    if tabulated:
        curve = load_curve(card["load_multiplier"], duration)
        load = np.interp(times, *curve)
    else:
        require("exact_curve_times_s" not in card, "Use curve-response to request exact_curve_times_s.")
        unit_step(card["load_multiplier"], duration)
        load = np.ones(steps + 1)
    modes = card["modes"]
    n = len(ratios)
    omega = frequencies[:n]
    grids = output_grids(card["saved_steps"], steps) if "saved_steps" in card else {}
    stiffness = omega ** 2
    drag = 2 * ratios * omega
    denominator = 1 + dt * drag / 2 + dt ** 2 * stiffness / 4
    # Each scalar mode has unit static response. Dimensional load and readout are in contributions.
    displacement = np.zeros(n)
    velocity = np.zeros(n)
    acceleration = stiffness * load[0]
    values = np.zeros((steps + 1, len(keys)))
    for i in range(1, steps + 1):
        predicted_q = displacement + dt * velocity + dt ** 2 * acceleration / 4
        predicted_v = velocity + dt * acceleration / 2
        acceleration = (stiffness * (load[i] - predicted_q) - drag * predicted_v) / denominator
        displacement = predicted_q + dt ** 2 * acceleration / 4
        velocity = predicted_v + dt * acceleration / 2
        values[i] = displacement @ contributions
    require(np.isfinite(values).all(), "The computed history contains a nonfinite value.")
    result = {
        "study_id": card["study_id"], "method": "independent reduced modal step response",
        "integration": {"method": "Newmark average acceleration", "gamma": 0.5, "beta": 0.25,
                        "time_step_s": dt, "end_s": duration, "initial_displacement": 0, "initial_velocity": 0,
                        "initial_acceleration_normalized": "omega_rad_s squared at 0+"},
        "channels": channels, "damping": card["damping"], "retained_modes": n,
        "omega_rad_s": omega.tolist(), "frequency_Hz": (omega / (2 * np.pi)).tolist(),
        "damping_ratios": ratios.tolist(), "cutoff": cutoff_info(modes, n, frequencies),
        "full_grid": peak_samples(values, times, np.arange(steps + 1), keys, signed_extrema=tabulated),
        "saved_steps": card.get("saved_steps"), "saved_step_one_at": {
            label: peak_samples(values, times, indexes, keys, signed_extrema=tabulated) for label, indexes in grids.items()}
    }
    static_response = dict(zip(keys, contributions.sum(axis=0).tolist()))
    if tabulated:
        result["method"] = "independent reduced modal response to a linearly interpolated multiplier"
        result["signed_static_response_at_unit_multiplier"] = static_response
        result["load_table"] = {"knots": len(curve[0]), "end_s": float(curve[0][-1]),
                                "initial_multiplier": float(load[0]), "multiplier_at_study_end": float(load[-1])}
        result["integration"]["initial_acceleration_normalized"] = (stiffness * load[0]).tolist()
        result["windows"] = window_samples(card.get("windows_s", {}), values, times, duration, grids, keys)
        if "exact_curve_times_s" in card:
            result["exact_curve_samples"] = exact_curve_samples(card["exact_curve_times_s"], duration,
                                                                 curve, omega, ratios, contributions, keys)
        if "periodic_reference" in card:
            result["periodic_reference"] = periodic_reference(card["periodic_reference"], curve, omega,
                                                               ratios, contributions, keys)
    else:
        result["signed_projected_static_equilibrium"] = static_response
    return times, values, result


def run_card(path, output, *, tabulated=False):
    path, output = Path(path), Path(output)
    require(not output.exists(), f"Choose a new output directory: {output}")
    input_sha256 = digest(path)
    times, values, result = reconstruct(read(path), tabulated=tabulated)
    require(digest(path) == input_sha256, "The input card changed during integration.")
    output.parent.mkdir(parents=True, exist_ok=True)
    filename = "curve-response.json" if tabulated else "step-response.json"
    with TemporaryDirectory(dir=output.parent, prefix=".modal-response-") as temporary:
        export = Path(temporary) / "result"
        export.mkdir()
        history = export / "history.csv"
        with history.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["time_s", *(c["key"] for c in result["channels"])])
            writer.writerows(np.column_stack((times, values)))
        write(export / filename, {**result, "input_sha256": input_sha256,
                                  "history": {"path": history.name, "sha256": digest(history)}})
        export.rename(output)
    return output / filename
