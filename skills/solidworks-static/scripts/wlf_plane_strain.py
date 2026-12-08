"""Check constrained thermo-viscoelastic probe histories with one shear Prony branch."""
import argparse
from bisect import bisect_left
import json
from pathlib import Path

import numpy as np
from scipy.integrate import solve_ivp


def bracket_time(times, target):
    """Return the bracketing indices and weights of a strictly increasing clock."""
    if not np.isfinite(target) or not len(times) or target < times[0] or target > times[-1]:
        raise ValueError("Target time lies outside the recorded clock")
    hi = bisect_left(times, target)
    if times[hi] == target:
        return hi, hi, 1.0, 0.0
    lo = hi - 1
    upper = (target - times[lo]) / (times[hi] - times[lo])
    return lo, hi, 1.0 - upper, upper


def interval_in_kelvin(value, unit):
    if unit not in ("F", "C", "K"):
        raise ValueError("Temperature scale must be F, C or K")
    return value * (5.0 / 9.0) if unit == "F" else value


def absolute_in_kelvin(value, unit):
    value = np.asarray(value, dtype=float)
    if unit == "F":
        value = interval_in_kelvin(value - 32.0, unit)
    elif unit not in ("C", "K"):
        raise ValueError("Temperature scale must be F, C or K")
    return value if unit == "K" else value + 273.15


def solve(request):
    """Integrate small-strain plane strain using an explicit thermal history in physical seconds."""
    clock = np.asarray(request["thermal_time_s"], dtype=float)
    samples = np.asarray(request["sample_times_s"], dtype=float)
    if (clock.ndim != 1 or len(clock) < 2 or not np.isfinite(clock).all() or
            np.any(np.diff(clock) <= 0)):
        raise ValueError("Thermal clock needs two or more strictly increasing finite times")
    if (samples.ndim != 1 or not len(samples) or not np.isfinite(samples).all() or
            np.any(np.diff(samples) <= 0) or samples[0] < clock[0] or samples[-1] > clock[-1]):
        raise ValueError("Sample times must increase within the thermal clock")

    history = request["temperature_at_probes"]
    if not history or any(not isinstance(key, str) or not key.strip() for key in history):
        raise ValueError("Supply named temperature probes")
    names = list(history)
    unit = request["temperature_unit"]
    given_temperature = np.asarray([history[name] for name in names], dtype=float)
    if given_temperature.shape != (len(names), len(clock)):
        raise ValueError("Each probe needs one temperature per thermal frame")
    temperatures_K = absolute_in_kelvin(given_temperature, unit)
    reference_K = float(absolute_in_kelvin(request["zero_strain_temperature"], unit))
    glass_K = float(absolute_in_kelvin(request["wlf_reference_temperature"], unit))
    if (not np.isfinite(temperatures_K).all() or np.min(temperatures_K) < 0 or
            not np.isfinite([reference_K, glass_K]).all() or min(reference_K, glass_K) < 0):
        raise ValueError("Invalid absolute temperature")
    c2 = request["wlf_c2_interval"]
    c2_K = interval_in_kelvin(float(c2["value"]), c2["unit"])
    c1 = float(request["wlf_c1"])
    young = float(request["young_pa"])
    poisson = float(request["poisson"])
    expansion = float(request["alpha_per_K"])
    fraction = float(request["shear_relaxation_fraction"])
    tau = float(request["shear_relaxation_time_s"])
    if (not np.isfinite([young, poisson, expansion, fraction, tau, c1, c2_K]).all() or
            young <= 0 or not -1 < poisson < .5 or not 0 <= fraction <= 1 or tau <= 0 or c1 < 0 or c2_K <= 0):
        raise ValueError("Invalid elastic, Prony or WLF material parameters")
    if np.any(c2_K + temperatures_K - glass_K <= 0.):
        raise ValueError("Thermal history reaches the WLF pole or its unsupported colder branch")

    bulk = young / (3 * (1 - 2 * poisson))
    shear = young / (2 * (1 + poisson))
    shear_branch = shear * fraction
    denominator = bulk + (4 / 3) * shear
    elastic_scale = 3 * bulk * expansion / denominator
    delay_scale = (4 / 3) * shear_branch / denominator
    delay = np.zeros(len(names))
    output = np.zeros((len(samples), len(names)))

    # Restart at measured thermal knots so an integration step cannot smooth a kink in the input.
    for i, (t0, t1) in enumerate(zip(clock[:-1], clock[1:])):
        if t0 >= samples[-1]:
            break
        end = min(t1, samples[-1])
        mask = (samples > t0) & (samples <= end)
        times = np.union1d(samples[mask], [end])
        base = temperatures_K[:, i]
        change = temperatures_K[:, i + 1] - base

        def rate(time, state):
            temp = base + change * ((time - t0) / (t1 - t0))
            delta = temp - glass_K
            with np.errstate(over="raise", invalid="raise", under="ignore"):
                shifted_rate = np.power(10.0, c1 * delta / (c2_K + delta)) / tau
            strain = elastic_scale * (temp - reference_K) + delay_scale * state
            return shifted_rate * (strain - state)

        integrated = solve_ivp(rate, (t0, end), delay, method="LSODA", lband=0, uband=0,
                               t_eval=times, rtol=1e-9, atol=1e-12)
        if not integrated.success or not np.isfinite(integrated.y).all():
            raise ValueError(f"WLF integration failed over {t0:g} to {end:g} s")
        selected = np.searchsorted(times, samples[mask])
        output[mask] = integrated.y[:, selected].T
        delay = integrated.y[:, -1]

    states = []
    for k, target in enumerate(samples):
        lo, hi, w_lo, w_hi = bracket_time(clock, target)
        temp_K = w_lo * temperatures_K[:, lo] + w_hi * temperatures_K[:, hi]
        given = w_lo * given_temperature[:, lo] + w_hi * given_temperature[:, hi]
        strain = elastic_scale * (temp_K - reference_K) + delay_scale * output[k]
        stress = -2 * (shear * strain - shear_branch * output[k])
        states.append({
            "time_s": float(target),
            "thermal_bracket_s": [float(clock[lo]), float(clock[hi])],
            "thermal_weights": [w_lo, w_hi],
            "thermal_sampling": "exact" if lo == hi else "linear",
            "probes": {name: {"temperature": float(given[j]), "axial_strain": float(strain[j]),
                             "transverse_normal_stress_pa": float(stress[j])} for j, name in enumerate(names)},
        })
    return {"temperature_unit": unit, "wlf_c2_interval_K": c2_K, "zero_strain_temperature_K": reference_K,
            "wlf_reference_temperature_K": glass_K, "bulk_modulus_pa": bulk, "unrelaxed_shear_modulus_pa": shear,
            "long_time_shear_modulus_pa": shear - shear_branch, "thermal_clock_range_s": clock[[0,-1]].tolist(),
            "initial_delayed_strain": "zero", "sign": "tension positive", "samples": states}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        request = json.loads(args.request.read_text(encoding="utf-8-sig"))
        result = solve(request)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write("\n")
    except (FloatingPointError, KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
