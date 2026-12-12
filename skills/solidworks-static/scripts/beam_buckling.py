"""Independent flexural buckling of a prismatic straight column on a line mesh."""

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path

import numpy as np
from scipy.linalg import eigh, solveh_banded
from scipy.optimize import brentq


CLAMPS = {"fixed": (0, 1), "pinned": (0,), "free": ()}
SUPPORTED = {("pinned", "pinned"), ("fixed", "free"), ("fixed", "fixed"), ("fixed", "pinned")}
GAUSS_POINTS = (1.0 + np.array([-math.sqrt(3/5), 0, math.sqrt(3/5)]))/2
GAUSS_WEIGHTS = np.array([5/18, 4/9, 5/18])


def require(condition, message):
    if not condition:
        raise ValueError(message)


def axial_preload(lengths, axial_rigidity, force):
    """Anchor the first axial DOF and solve the signed end-force problem."""
    rate = axial_rigidity / lengths
    bands = np.zeros((2, len(rate)))
    bands[0, 1:] = -rate[1:]
    bands[1] = rate + np.r_[rate[1:], 0.0]
    applied = np.zeros(len(rate))
    applied[-1] = force
    # The tridiagonal LAPACK routine expects an off-diagonal entry.
    free = applied / rate if len(rate) == 1 else solveh_banded(bands, applied)
    displacement = np.r_[0.0, free]
    tension = rate * np.diff(displacement)
    reaction = -tension[0]
    free_residual = np.r_[tension[:-1] - tension[1:], tension[-1] - force]
    residual = max(abs(reaction + force), float(np.max(abs(free_residual))))
    require(np.max(tension) < 0 and displacement[-1] < 0 and residual < 1e-8 * abs(force),
            "The axial preload is not a balanced compression")
    return displacement, tension, dict(
        applied_axial_force_N=force,
        anchor_reaction_N=float(reaction),
        end_force_balance_residual_N=float(reaction + force),
        maximum_free_axial_residual_N=float(np.max(abs(free_residual))),
        member_force_tension_positive_N=tension.tolist(),
        end_displacement_m=float(displacement[-1]),
    )


def bending_matrices(lengths, EI, tension):
    stiffness = np.broadcast_to(np.asarray(EI, float), lengths.shape)
    require(np.all(np.isfinite(stiffness)) and stiffness.min()>0, "Invalid bending stiffness")
    size = 2 * (len(lengths) + 1)
    elastic = np.zeros((size, size))
    geometric = np.zeros_like(elastic)
    # Scale slopes to the dimension of the displacements before the eigen solve.
    slope_length = lengths.mean()
    transform = np.diag([1.0, 1.0 / slope_length, 1.0, 1.0 / slope_length])
    for i, h in enumerate(lengths):
        h2 = h * h
        bending = stiffness[i] / h**3 * np.array([
            [12, 6*h, -12, 6*h],
            [6*h, 4*h2, -6*h, 2*h2],
            [-12, -6*h, 12, -6*h],
            [6*h, 2*h2, -6*h, 4*h2],
        ])
        # C=-N is positive in compression and multiplies the Hermite slope energy.
        initial_stress = -tension[i] / (30*h) * np.array([
            [36, 3*h, -36, 3*h],
            [3*h, 4*h2, -3*h, -h2],
            [-36, -3*h, 36, -3*h],
            [3*h, -h2, -3*h, 4*h2],
        ])
        dofs = slice(2*i, 2*i + 4)
        elastic[dofs, dofs] += transform @ bending @ transform
        geometric[dofs, dofs] += transform @ initial_stress @ transform
    return elastic, geometric, slope_length


def hermite_coefficients(lengths, mode):
    dw = np.diff(mode[:, 0])
    left, right = mode[:-1, 1], mode[1:, 1]
    return 3*dw - lengths*(2*left + right), -2*dw + lengths*(left + right)


def energy_factor(lengths, EI, tension, mode):
    """Evaluate the energy ratio without subtracting large assembled terms."""
    a2, a3 = hermite_coefficients(lengths, mode)
    s = GAUSS_POINTS
    h = lengths[:, None]
    slope = mode[:-1, 1, None] + (2*a2[:, None]*s + 3*a3[:, None]*s**2) / h
    curvature = (2*a2[:, None] + 6*a3[:, None]*s) / h**2
    elastic = (EI * lengths) @ (curvature**2 @ GAUSS_WEIGHTS)
    geometric = (-tension * lengths) @ (slope**2 @ GAUSS_WEIGHTS)
    require(elastic > 0 and geometric > 0, "First mode has nonpositive bending or slope energy")
    return float(elastic/geometric)


def first_flexural_mode(lengths, EI, tension, anchor, loaded):
    k, g, slope_length = bending_matrices(lengths, EI, tension)
    end = len(k) - 2
    constrained = [*CLAMPS[anchor], *(end + i for i in CLAMPS[loaded])]
    free = np.delete(np.arange(len(k)), constrained)
    require(len(free) > 0, "The mesh has no free bending DOFs. Add an interior station.")
    k = k[np.ix_(free, free)]
    g = g[np.ix_(free, free)]
    last = len(free) - 1
    # The largest positive reciprocal eigenvalue gives the smallest positive load factor.
    reciprocal, vectors = eigh(g, k, subset_by_index=[last, last], driver="gvx")
    require(reciprocal[0] > 0, "No positive flexural buckling factor")
    algebraic = 1.0 / reciprocal[0]
    q = vectors[:, 0]
    mode = np.zeros(2*(len(lengths)+1))
    mode[free] = q
    mode = mode.reshape(-1, 2)
    mode[:, 1] /= slope_length
    factor = energy_factor(lengths, EI, tension, mode)
    elastic_action = k @ q
    geometric_action = factor * (g @ q)
    residual = np.linalg.norm(elastic_action - geometric_action) / (
        np.linalg.norm(elastic_action) + np.linalg.norm(geometric_action))
    require(abs(factor/algebraic - 1) < 1e-6 and residual < 1e-5,
            "First eigenpair fails the equation residual or element energy check")
    return factor, float(algebraic), mode, float(residual)


def characteristic(anchor, loaded, s):
    if anchor == "pinned":
        beta = math.pi
        return beta, "sin(beta)=0", np.sin(beta*s)
    if loaded == "free":
        beta = math.pi / 2
        return beta, "cos(beta)=0", 1 - np.cos(beta*s)
    if loaded == "fixed":
        beta = 2 * math.pi
        return beta, "2*(1-cos(beta))-beta*sin(beta)=0", 1 - np.cos(beta*s)

    def determinant(beta):
        return math.sin(beta) - beta*math.cos(beta)

    beta = brentq(determinant, math.pi, 1.5*math.pi, xtol=1e-14)
    mode = beta*(1 - np.cos(beta*s)) + np.sin(beta*s) - beta*s
    return beta, "sin(beta)-beta*cos(beta)=0", mode


def solve(request):
    require(request["schema_version"] == 1, "Unsupported request schema")
    source = request["mesh_source"]
    require(source in ("verified_native_beam", "constructed_line"), "Specify the line-mesh provenance")
    anchor, loaded = request["anchor_bending"], request["loaded_end_bending"]
    require((anchor, loaded) in SUPPORTED, "Unsupported bending restraint pair")
    require(request["anchor_axially_fixed"] is True and request["loaded_end_axially_free"] is True,
            "The supported preload fixes the anchor and releases the loaded axial DOF")
    stations = np.asarray(request["stations_m"], dtype=float)
    require(stations.ndim == 1 and len(stations) >= 2 and np.isfinite(stations).all(),
            "At least two finite line stations are required")
    lengths = np.diff(stations)
    require(np.all(np.isfinite(lengths) & (lengths > 0)), "Line stations must increase from the anchor")
    E, area, weak, strong, force = (float(request[key]) for key in
        ("young_pa", "area_m2", "weak_inertia_m4", "strong_inertia_m4", "reference_axial_force_N"))
    require(all(math.isfinite(x) for x in (E, area, weak, strong, force))
            and E > 0 and area > 0 and 0 < weak <= strong and force < 0,
            "Need positive section and modulus, ordered principal inertias, and a signed compressive force")

    displacement, tension, preload = axial_preload(lengths, E*area, force)
    factor, algebraic, mode, residual = first_flexural_mode(lengths, E*weak, tension, anchor, loaded)
    span = float(stations[-1] - stations[0])
    s = GAUSS_POINTS
    sample_x = (stations[:-1, None]-stations[0] + lengths[:, None]*s)/span
    beta, equation, exact_shape = characteristic(anchor, loaded, sample_x)
    exact = E * weak * (beta/span)**2
    a2, a3 = hermite_coefficients(lengths, mode)
    w = mode[:-1, 0, None] + (lengths*mode[:-1, 1])[:, None]*s + a2[:, None]*s**2 + a3[:, None]*s**3
    measure = lengths[:, None]*GAUSS_WEIGHTS
    modal_dot = np.sum(measure*w*exact_shape)
    mac = modal_dot**2 / (np.sum(measure*w**2) * np.sum(measure*exact_shape**2))
    if modal_dot < 0:
        mode *= -1
    mode /= max(np.max(abs(mode[:, 0])), np.max(abs(w)))
    critical = -force*factor
    return dict(
        schema_version=1,
        scope="independent linear elastic flexural buckling on a supplied line mesh",
        mesh_source=source,
        span_m=span, elements=len(lengths), anchor_bending=anchor, loaded_end_bending=loaded,
        loaded_end_axially_free=True, preload=preload,
        first_weak_axis_positive_factor=factor,
        algebraic_factor=algebraic,
        critical_weak_axis_load_N=critical,
        critical_strong_axis_load_N=critical*(strong/weak),
        eigen_residual=residual,
        analytical=dict(characteristic_equation=equation, first_positive_beta=beta,
                        critical_weak_axis_load_N=exact, effective_length_factor=math.pi/beta,
                        weak_axis_relative_difference=critical/exact-1, shape_MAC=min(1.0, float(mac))),
        nodal_columns=["station_m", "axial_preload_displacement_m", "normalized_weak_axis_displacement",
                       "normalized_weak_axis_slope"],
        nodal_values=np.column_stack((stations, displacement, mode)).tolist(),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--input-sha256")
    args = parser.parse_args()
    data = args.request.read_bytes()
    digest = sha256(data).hexdigest()
    require(args.input_sha256 is None or digest == args.input_sha256.lower(), "Request SHA-256 differs")
    result = solve(json.loads(data.decode("utf-8-sig")))
    result["input_sha256"] = digest
    with args.output.open("x", encoding="utf-8", newline="\n") as output:
        json.dump(result, output, indent=2, allow_nan=False)
        output.write("\n")


if __name__ == "__main__":
    main()
