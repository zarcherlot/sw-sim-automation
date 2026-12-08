"""Finite 1-D slab with a sinusoidal right end and uniform initial/left temperature."""
import argparse
import json
from pathlib import Path

import numpy as np


def solve(*, length_m, x_m, diffusivity_m2_s, amplitude_K, frequency_Hz, phase_rad,
          initial_C, times_s, modes=2048):
    values = [length_m, x_m, diffusivity_m2_s, amplitude_K, frequency_Hz, phase_rad, initial_C]
    if not np.all(np.isfinite(values)) or min(length_m, diffusivity_m2_s, frequency_Hz) <= 0 or not 0 <= x_m <= length_m:
        raise ValueError("Check the finite slab geometry, diffusivity and drive frequency.")
    t = np.asarray(times_s, dtype=float)
    if t.ndim != 1 or not t.size or not np.all(np.isfinite(t) & (t >= 0)):
        raise ValueError("Provide one or more finite, nonnegative times in seconds.")
    if type(modes) is not int or modes < 1:
        raise ValueError("Provide a positive integer sine-mode count.")
    omega = 2*np.pi*frequency_Hz
    gamma = np.sqrt(1j*omega/diffusivity_m2_s)
    # Stable sinh(gamma*x)/sinh(gamma*L), including large diffusive attenuation.
    transfer = np.exp(-gamma*(length_m-x_m))*np.expm1(-2*gamma*x_m)/np.expm1(-2*gamma*length_m)
    phasor = amplitude_K*np.exp(1j*phase_rad)
    periodic = np.imag(phasor*transfer*np.exp(1j*omega*t))
    periodic_initial = float(np.imag(phasor*transfer))
    n = np.arange(1, modes+1)
    k = n*np.pi/length_m
    if x_m == 0 or x_m == length_m:
        weights = np.zeros(modes)
    else:
        # Project minus the periodic initial field onto the two homogeneous Dirichlet ends.
        weights = (2/length_m)*(-1.)**n*k*np.imag(phasor/(k*k + gamma*gamma))*np.sin(k*x_m)
    rates = diffusivity_m2_s*k*k
    startup = np.array([weights @ np.exp(-rates*time) if time else -periodic_initial for time in t])
    return {"scope": "uniform initial and fixed left baseline; right baseline plus A sin(omega t + phase)",
            "period_s": 1/frequency_Hz, "transfer_magnitude": float(abs(transfer)),
            "transfer_principal_phase_rad": float(np.angle(transfer)), "modes": modes,
            "initial_modal_residual_K": None if x_m == length_m else float(periodic_initial+weights.sum()),
            "initial_right_limit_C": float(initial_C+np.imag(phasor)),
            "samples": [{"time_s": float(time), "periodic_offset_K": float(p), "startup_offset_K": float(s),
                         "temperature_C": float(initial_C+p+s)}
                        for time, p, s in zip(t, periodic, startup)]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.request.resolve() == args.output.resolve():
        parser.error("Choose a separate output.")
    result = solve(**json.loads(args.request.read_text(encoding="utf-8-sig")))
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False)+"\n", encoding="utf-8")


if __name__ == "__main__":
    main()
