"""Solve an undamped serial spring system with one translation per mass."""
import argparse
import hashlib
import json
import math
from pathlib import Path

import numpy as np


# lbf / in to N / m, also lbf s^2 / in to kg.
IPS_TO_SI = 0.45359237 * 9.80665 / 0.0254
UNITS = {"SI": 1.0, "IPS": IPS_TO_SI}


def physical_value(value, label, positive=False):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or (positive and value == 0)):
        raise ValueError(f"Invalid {label}: {value!r}.")
    return float(value)


def ordered_values(values, label, count, positive=False):
    if not isinstance(values, list) or len(values) != count:
        raise ValueError(f"{label} must list {count} values in coordinate order.")
    return np.array([physical_value(value, label, positive) for value in values])


def axial_pair_eigensystem(masses, ground, coupling, spring_matrix):
    inverse_roots = 1 / np.sqrt(masses)
    normalized = inverse_roots[:, None] * spring_matrix * inverse_roots[None, :]
    if not np.isfinite(normalized).all():
        raise ValueError("Mass-normalized stiffness exceeds the floating-point range.")
    eigenvalues, orthonormal = np.linalg.eigh(0.5 * normalized + 0.5 * normalized.T)
    if coupling > 0:
        # Compute the small root from the determinant in spring parameters.
        # Subtraction of the two large coupling terms can erase weak grounding.
        largest = eigenvalues[1]
        left, right = ground / masses
        eigenvalues[0] = (left / largest) * right + (coupling / masses[0] / largest) * right
        eigenvalues[0] += (coupling / masses[1] / largest) * left
    return eigenvalues, orthonormal


def serial_eigensystem(masses, ground, couplings, differences, rigid_modes):
    # Factor K through weighted spring extensions to avoid subtracting large
    # nearly equal terms when a link or ground support is weak.
    extension = np.vstack((np.diag(np.sqrt(ground)), np.sqrt(couplings)[:, None] * differences))
    normalized = extension / np.sqrt(masses)
    if not np.isfinite(normalized).all():
        raise ValueError("Mass-normalized spring extensions exceed the floating-point range.")
    _, singular_values, right = np.linalg.svd(normalized, full_matrices=False)
    eigenvalues = singular_values[::-1] ** 2
    # An ungrounded connected group has exactly one rigid translation.
    eigenvalues[:rigid_modes] = 0
    return eigenvalues, right[::-1].T.copy()


def solve(card):
    """Return frequencies, mass-normalized shapes and equilibrium diagnostics in SI."""
    units = card["unit_system"]
    if units not in UNITS:
        raise ValueError("Use SI (kg, N/m) or IPS (lbf s^2/in, lbf/in).")
    coordinates = card["coordinate_ids"]
    if (not isinstance(coordinates, list) or len(coordinates) < 2
            or not all(isinstance(name, str) and name.strip() for name in coordinates)
            or len(set(coordinates)) != len(coordinates)):
        raise ValueError("Give distinct coordinate identifiers in common positive-axis order.")

    count = len(coordinates)
    legacy_pair = "coupling_stiffness" in card
    if legacy_pair and (count != 2 or "coupling_stiffnesses" in card):
        raise ValueError("Use the singular coupling stiffness only for the two-coordinate input.")
    factor = UNITS[units]
    masses = ordered_values(card["masses"], "masses", count, positive=True) * factor
    ground = ordered_values(card["ground_stiffnesses"], "ground stiffnesses", count) * factor
    supplied_couplings = [card["coupling_stiffness"]] if legacy_pair else card.get("coupling_stiffnesses")
    couplings = ordered_values(supplied_couplings, "adjacent coupling stiffnesses", count-1) * factor
    differences = np.diff(np.eye(count), axis=0)
    spring_matrix = np.diag(ground) + differences.T @ (couplings[:, None] * differences)
    if not np.isfinite(masses).all() or not np.isfinite(spring_matrix).all():
        raise ValueError("Unit conversion or spring assembly exceeds the floating-point range.")

    disconnected_at = np.flatnonzero(couplings == 0) + 1
    rigid_modes = sum(not np.any(group) for group in np.split(ground, disconnected_at))
    if legacy_pair:
        eigenvalues, orthonormal = axial_pair_eigensystem(masses, ground, couplings[0], spring_matrix)
    else:
        eigenvalues, orthonormal = serial_eigensystem(masses, ground, couplings, differences, rigid_modes)
    if (not np.isfinite(eigenvalues).all() or np.any(eigenvalues < 0)
            or np.count_nonzero(eigenvalues == 0) != rigid_modes):
        raise ValueError("Eigenvalues outside the representable range for this spring topology.")

    repeated_pairs = [math.isclose(a, b, rel_tol=64 * np.finfo(float).eps)
                      for a, b in zip(eigenvalues, eigenvalues[1:])]
    repeated_modes = np.array([False, *repeated_pairs]) | np.array([*repeated_pairs, False])
    shapes = orthonormal / np.sqrt(masses)[:, None]
    modes = []
    for index, (eigenvalue, shape) in enumerate(zip(eigenvalues, shapes.T), 1):
        occupied = np.flatnonzero(shape)
        shape *= math.copysign(1.0, shape[occupied[0]])
        unit_peak = shape / np.max(np.abs(shape))
        occupied_peaks = unit_peak[unit_peak != 0]
        phase = "in_phase" if np.all(occupied_peaks > 0) else "out_of_phase"
        if len(occupied_peaks) == 1:
            phase = "single_coordinate"
        if repeated_modes[index-1]:
            phase = "undetermined_within_repeated_eigenspace"

        ground_force = ground * unit_peak
        link_force = couplings * (differences @ unit_peak)
        restoring = ground_force + differences.T @ link_force
        inertia = eigenvalue * masses * unit_peak
        dof_scale = np.max(np.abs(spring_matrix)) + np.max(np.abs(eigenvalue * masses))
        force_scale = np.max(np.abs(ground_force)) + np.max(np.abs(inertia))
        residual = np.max(np.abs(restoring - inertia)) / (dof_scale or 1)
        force_balance = abs(math.fsum(ground_force - inertia)) / (force_scale or 1)
        rad_s = math.sqrt(eigenvalue)
        modes.append({
            "mode": index, "classification": "rigid_body" if eigenvalue == 0 else "elastic",
            "eigenvalue_rad2_s2": float(eigenvalue), "angular_rad_s": rad_s, "hz": rad_s / (2 * math.pi),
            "phase": phase, "eigenvector_mass_normalized": shape.tolist(),
            "eigenvector_unit_peak": unit_peak.tolist(),
            "restoring_per_peak_amplitude_N_per_m": restoring.tolist(),
            "inertia_per_peak_amplitude_N_per_m": inertia.tolist(),
            "scaled_eigen_residual": float(residual), "scaled_net_force_residual": float(force_balance),
        })
    mass_gram = shapes.T @ (masses[:, None] * shapes)
    result = {
        "schema_version": 1,
        "method": "undamped_two_mass_axial_model" if legacy_pair else "undamped_serial_mass_spring_model",
        "input": card,
        "coordinate_ids": coordinates, "masses_kg": masses.tolist(),
        "ground_stiffnesses_N_per_m": ground.tolist(),
        "mass_matrix_kg": np.diag(masses).tolist(), "stiffness_matrix_N_per_m": spring_matrix.tolist(),
        "rigid_body_mode_count": rigid_modes, "repeated_eigenvalue": bool(repeated_modes.any()),
        "mass_orthogonality_gram": mass_gram.tolist(),
        "mesh_screening": "not_applicable", "modes": modes,
    }
    if legacy_pair:
        result["coupling_stiffness_N_per_m"] = float(couplings[0])
    else:
        result["coupling_stiffnesses_N_per_m"] = couplings.tolist()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="JSON card with explicit mass and spring units.")
    parser.add_argument("output", type=Path, help="New JSON file for modal evidence.")
    args = parser.parse_args()
    raw = args.input.read_bytes()
    result = solve(json.loads(raw.decode("utf-8-sig")))
    result["input_sha256"] = hashlib.sha256(raw).hexdigest()
    payload = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(payload)


if __name__ == "__main__":
    main()
