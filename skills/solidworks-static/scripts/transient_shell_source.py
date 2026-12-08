"""Piecewise-linear face fluxes and volumetric supplies on a planar thermal shell."""
from fractions import Fraction
from functools import lru_cache
from itertools import chain

import numpy as np

from steady_shell_thermal import face_heat_load, unique_id
from steady_solid_thermal import number
from transient_p1_thermal import SCHEMES, require, theta_advance


def time_value(value):
    number(value, "time_s")
    return Fraction(str(value))


def source_curve(points, end, ordinate="source multiplier"):
    require(isinstance(points, list) and len(points) >= 2 and
            all(isinstance(p, list) and len(p) == 2 for p in points), f"Expected [time_s, {ordinate}] pairs.")
    times = [time_value(t) for t, _ in points]
    factors = [number(value, ordinate) for _, value in points]
    require(times[0] == 0 and all(a < b for a, b in zip(times, times[1:])) and times[-1] >= end,
            "Curve times must increase from zero and cover the requested interval.")
    return times, factors


def shell_sources(mesh, sources, thickness, tolerance, end):
    require(isinstance(sources, list) and sources, "Provide at least one distributed heat source.")
    curves, report, knots = [], {}, set()
    for item in sources:
        require(isinstance(item, dict), "Expected a heat source object.")
        name = unique_id(item, report, "heat source")
        region = dict(item)
        times, factors = (source_curve(region.pop("time_factors"), end) if "time_factors" in region else
                          ([0, end], [1., 1.]))
        flux_key, density_key = "surface_flux_W_per_m2", "volumetric_power_W_per_m3"
        require(region.keys() <= {"id", "element_ids", "native_node_ids", "area_m2", flux_key, density_key}
                and "element_ids" in region and (flux_key in region) != (density_key in region),
                "Each source needs a selected shell region and one surface flux or volumetric supply.")
        if flux_key in region:
            flux = number(region.pop(flux_key), flux_key)
            region[density_key] = flux/thickness
        load, info = face_heat_load(mesh, [region], thickness, tolerance)
        report[name] = info[name]
        if flux_key in item:
            report[name][flux_key] = flux
        report[name]["input_quantity"] = flux_key if flux_key in item else density_key
        report[name]["time_factors"] = [[float(t), v] for t, v in zip(times, factors)]
        knots.update(t for t in times if 0 < t < end)
        curves.append((load, np.asarray(times, dtype=float), factors))

    def supply(t):
        return sum(load*np.interp(float(t), times, factors) for load, times, factors in curves)

    return supply, report, knots


def integration_intervals(dt, steps, knots, sample_times):
    """Return accepted intervals and sample branches that start from their preceding accepted state."""
    width = time_value(dt)
    end = steps*width
    grid = sorted({i*width for i in range(steps+1)} | knots)
    require(isinstance(sample_times, list), "sample_times_s must be a list of seconds.")
    samples = sorted(set(time_value(t) for t in sample_times))
    require(all(0 <= t <= end for t in samples), "Sample time outside the study interval.")
    anchors = set(grid)
    queries = iter(t for t in samples if t not in anchors)
    sample = next(queries, None)
    for start, stop in zip(grid, grid[1:]):
        partial = []
        while sample is not None and sample < stop:
            partial.append(sample)
            sample = next(queries, None)
        for t in chain(partial, (stop,)):
            yield start,t,t==stop


def source_steps(mass, heat, initial, fixed, prescribed, dt, steps, supply, knots, sample_times,
                 prescribed_at=None, scheme="crank_nicolson"):
    free = np.setdiff1d(np.arange(len(initial)), fixed)

    @lru_cache(maxsize=4)
    def advance_for(h):
        return theta_advance(mass, heat, float(h), SCHEMES[scheme], free, fixed, prescribed)

    u = initial
    for start,t,committed in integration_intervals(dt,steps,knots,sample_times):
        h = t-start
        end_load = supply(t)
        step_load = end_load if scheme=="backward_euler" else .5*(supply(start)+end_load)
        values = None if prescribed_at is None else prescribed_at(t)
        new, evaluation, rate = advance_for(h)(u,step_load,values)
        yield float(t),float(h),committed,new,evaluation,rate,step_load,float(end_load.sum())
        if committed:
            u = new
