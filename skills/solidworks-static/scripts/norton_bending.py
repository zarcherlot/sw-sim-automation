"""Pure bending of a rectangular section with small-strain Norton creep."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy.integrate import solve_ivp

from rectangular_bending import finite_number


def validated_inputs(request):
    if request.get("schema_version") != 1 or request.get("time_power") != 1:
        raise ValueError("Expected schema version 1 and accumulated creep time_power of 1")
    width = finite_number(request["width_m"], "width_m", positive=True)
    depth = finite_number(request["depth_m"], "depth_m", positive=True)
    young = finite_number(request["young_pa"], "young_pa", positive=True)
    coefficient = finite_number(request["creep_a_pa_n_s"], "creep_a_pa_n_s")
    exponent = finite_number(request["stress_exponent"], "stress_exponent")
    if coefficient < 0 or exponent < 1:
        raise ValueError("Norton coefficient must be nonnegative and stress exponent at least 1")

    history = request["moment_history_s_Nm"]
    if not isinstance(history, list) or len(history) < 2 or any(
        not isinstance(knot, list) or len(knot) != 2 for knot in history
    ):
        raise ValueError("Provide at least two moment knots [seconds, N*m]")
    knots = np.array([
        [finite_number(t, "moment time in seconds"), finite_number(m, "section moment in N*m")]
        for t, m in history
    ])
    if knots[0, 0] != 0 or not np.all(np.diff(knots[:, 0]) > 0):
        raise ValueError("Moment clock must start at zero and strictly increase")

    times = np.array([finite_number(x, "output time in seconds") for x in request["output_times_s"]])
    if len(times) == 0 or not np.all(np.diff(times) > 0) or times[0] < 0 or times[-1] > knots[-1, 0]:
        raise ValueError("Output times must strictly increase within the moment history")
    offsets = np.array([finite_number(x, "signed probe offset in meters") for x in request["probe_offsets_m"]])
    if len(offsets) == 0 or np.any(np.abs(offsets) > depth / 2):
        raise ValueError("Probe offsets must lie within the rectangular depth")

    orders = request.get("quadrature_orders", [64, 128])
    if (not isinstance(orders, list) or len(orders) != 2 or
            any(type(order) is not int for order in orders) or not 8 <= orders[0] < orders[1] <= 512):
        raise ValueError("Provide two increasing Gauss quadrature orders from 8 through 512")
    return width, depth, young, coefficient, exponent, knots, times, offsets, orders


def integrate_history(knots, times, offsets, order, rate_scale, exponent, moment_scale):
    abscissae, weights = np.polynomial.legendre.leggauss(order)
    abscissae = (abscissae + 1) / 2
    moment_weights = 1.5 * weights * abscissae
    fibres = np.r_[abscissae, offsets]
    state = knots[0, 1] / moment_scale * fibres
    stresses = {0.: state.copy()}
    evaluations = 0

    for (start, moment), (stop, next_moment) in zip(knots[:-1], knots[1:], strict=True):
        duration = stop - start
        ramp = (next_moment - moment) / moment_scale

        def rate(_fraction, stress):
            norton = np.sign(stress) * np.abs(stress)**exponent
            return fibres * ramp + duration * rate_scale * (fibres * (moment_weights @ norton[:order]) - norton)

        observed = times[(start < times) & (times < stop)]
        stamps = np.r_[observed, stop]
        solve = solve_ivp(rate, (0., 1.), state, method="DOP853", t_eval=(stamps - start) / duration,
                          rtol=2e-10, atol=2e-11)
        if not solve.success or not np.isfinite(solve.y).all():
            raise ValueError(f"Creep integration failed in [{start:g}, {stop:g}] s: {solve.message}")
        state = solve.y[:, -1]
        stresses.update(zip(stamps, solve.y.T, strict=True))
        evaluations += solve.nfev

    selected = np.array([stresses[t] for t in times])
    integrated_moments = moment_scale * (selected[:, :order] @ moment_weights)
    return selected[:, order:], integrated_moments, evaluations


def calculate(request):
    (width, depth, young, coefficient, exponent, knots, times, offsets, orders) = validated_inputs(request)
    half_depth = depth / 2
    inertia = finite_number(width * depth**3 / 12, "section second moment", positive=True)
    moment_scale = np.max(np.abs(knots[:, 1]))
    stress_scale = moment_scale * half_depth / inertia
    rate_scale = 0. if moment_scale == 0 else finite_number(
        young * coefficient * float(stress_scale)**(exponent - 1), "normalized Norton rate"
    )
    scales_m = moment_scale if moment_scale > 0 else 1.
    unsigned_offsets = np.abs(offsets) / half_depth
    directions = np.sign(offsets)
    moments = np.interp(times, knots[:, 0], knots[:, 1])
    elastic = moments[:, None] * offsets[None, :] / inertia
    held_moment_outer_stress = moments[:, None] * (2 + 1 / exponent) / (2 * width * half_depth**2)
    steady = held_moment_outer_stress * directions * unsigned_offsets**(1 / exponent) if coefficient > 0 else None

    levels = []
    profiles = []
    for order in orders:
        normalized, integrated, evaluations = integrate_history(
            knots, times, unsigned_offsets, order, rate_scale, exponent, scales_m
        )
        profile = normalized * stress_scale * directions
        profiles.append(profile)
        levels.append({
            "order": order, "evaluations": evaluations,
            "maximum_moment_residual_Nm": float(np.max(np.abs(integrated - moments))),
            "integrated_moment_Nm": integrated.tolist(),
        })
    return {
        "schema_version": 1,
        "scope": "Rectangular homogeneous section, plane sections, uniaxial small-strain Norton law, pure moment",
        "section_moment_sign": "Positive moment gives tension at positive signed offset in the elastic limit",
        "second_moment_m4": inertia, "probe_offsets_m": offsets.tolist(),
        "quadrature": levels,
        "maximum_quadrature_profile_difference_Pa": float(np.max(np.abs(profiles[1] - profiles[0]))),
        "samples": [
            {
                "time_s": float(t), "moment_Nm": float(moment),
                "elastic_at_current_moment_Pa": elastic[i].tolist(),
                "transient_stress_Pa": profiles[1][i].tolist(),
                "held_moment_steady_stress_Pa": None if steady is None else steady[i].tolist(),
            }
            for i, (t, moment) in enumerate(zip(times, moments, strict=True))
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path, help="Section properties, SI Norton constants, actual moment history and probes")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = args.request.read_bytes()
        out = calculate(json.loads(raw.decode("utf-8-sig")))
        out["request"] = {"path": args.request.resolve().as_posix(), "sha256": hashlib.sha256(raw).hexdigest()}
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(out, stream, indent=2, allow_nan=False)
            stream.write("\n")
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()

