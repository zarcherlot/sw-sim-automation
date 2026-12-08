"""Solve a linear 3D truss and check signed axial forces from bound CWR fields."""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np


def require(condition, message):
    if not condition:
        raise ValueError(message)


def vectors(values, nodes, name, *, complete):
    require(isinstance(values, dict) and values.keys() <= nodes.keys(), f"Unknown joint in {name}.")
    if complete:
        require(values.keys() == nodes.keys(), f"{name} needs a vector at every joint.")
    array = np.array([values.get(node, (0, 0, 0)) for node in nodes], dtype=float)
    require(array.shape == (len(nodes), 3) and np.isfinite(array).all(), f"{name} needs finite 3D vectors.")
    return array


def member_compatibility(members, nodes, positions):
    require(isinstance(members, dict) and members, "At least one axial member is required.")
    compatibility = np.zeros((len(members), 3 * len(nodes)))
    sections = np.zeros((len(members), 3))
    for row, (label, member) in enumerate(members.items()):
        ends = member["ends"]
        require(len(ends) == 2 and all(end in nodes for end in ends) and ends[0] != ends[1],
                f"{label} needs two distinct known joints.")
        i, j = (nodes[end] for end in ends)
        chord = positions[j] - positions[i]
        length = np.linalg.norm(chord)
        young, area = (member[key] for key in ("young_pa", "area_m2"))
        require(all(type(value) in (int, float) and np.isfinite(value) and value > 0 for value in (young, area))
                and np.isfinite(length) and length > 0, f"{label} needs a positive length, modulus and area.")
        axis = chord / length
        compatibility[row, 3*i:3*i+3] = -axis
        compatibility[row, 3*j:3*j+3] = axis
        sections[row] = length, young, area
    return compatibility, sections


def equilibrium(positions, origin, applied, reactions, reaction_moments):
    total = applied + reactions
    return {
        "force_closure_N": np.sum(total, axis=0).tolist(),
        "moment_closure_Nm": np.sum(np.cross(positions - origin, total) + reaction_moments, axis=0).tolist(),
    }


def field_results(displacement, reactions, reaction_moments, stiffness, compatibility, sections,
                  nodes, members, positions, origin, applied, fixed):
    extension = compatibility @ displacement.ravel()
    axial_force = stiffness * extension
    residual = (compatibility.T @ axial_force).reshape(-1, 3) - applied - reactions
    return {
        "joint_displacement_m": dict(zip(nodes, displacement.tolist())),
        "reaction_N": dict(zip(nodes, reactions.tolist())),
        "member_axial_force_N": dict(zip(members, axial_force.tolist())),
        "member_axial_stress_Pa": dict(zip(members, (axial_force / sections[:, 2]).tolist())),
        "member_extension_m": dict(zip(members, extension.tolist())),
        "joint_equilibrium_residual_squared_N2": float(np.sum(residual**2)),
        "restrained_translation_max_m": float(np.max(np.abs(displacement.ravel()[fixed]), initial=0)),
        "free_direction_reaction_max_N": float(np.max(np.abs(reactions.ravel()[~fixed]), initial=0)),
        "reaction_couple_max_Nm": float(np.max(np.linalg.norm(reaction_moments, axis=1))),
        **equilibrium(positions, origin, applied, reactions, reaction_moments),
    }


def solve(request):
    """Use minimum complementary energy on the effective translational stiffness space."""
    require(request["schema_version"] == 1, "Unsupported truss request schema.")
    nodes = {label: i for i, label in enumerate(request["joints_m"])}
    require(len(nodes) >= 2, "At least two physical joints are required.")
    positions = vectors(request["joints_m"], nodes, "joint positions in metres", complete=True)
    applied = vectors(request["forces_N"], nodes, "applied forces in newtons", complete=False)
    restraints = request["fixed_translations"]
    require(isinstance(restraints, dict) and restraints.keys() <= nodes.keys() and
            all(isinstance(mask, list) and len(mask) == 3 and all(type(flag) is bool for flag in mask)
                for mask in restraints.values()), "Fixed translations require a Boolean XYZ triplet per restrained joint.")
    fixed = np.array([restraints.get(node, [False] * 3) for node in nodes]).ravel()
    free = ~fixed
    origin = np.asarray(request.get("moment_origin_m", (0, 0, 0)), dtype=float)
    require(origin.shape == (3,) and np.isfinite(origin).all(), "Moment origin requires a finite XYZ point in metres.")
    members = request["members"]
    compatibility, sections = member_compatibility(members, nodes, positions)
    length, young, area = sections.T
    stiffness = young * area / length
    require(np.isfinite(stiffness).all() and np.all(stiffness > 0), "Axial stiffness is outside the numerical range.")
    root_stiffness = np.sqrt(stiffness)

    # A stress-state coordinate weighted by sqrt(EA/L) has Euclidean complementary energy.
    force_matrix = compatibility[:, free].T * root_stiffness
    left, singular, right = np.linalg.svd(force_matrix, full_matrices=False)
    rank_rtol = max(force_matrix.shape) * np.finfo(float).eps
    rank = int(np.count_nonzero(singular > singular[0] * rank_rtol)) if singular.size else 0
    modes = left[:, :rank]
    free_load = applied.ravel()[free]
    modal_load = modes.T @ free_load
    incompatible = free_load - modes @ modal_load
    norm = np.linalg.norm(free_load)
    squared_residual = float(incompatible @ incompatible)
    mechanisms = int(free.sum()) - rank
    result = {
        "schema_version": 1, "axial_sign_convention": "positive in tension along the member axis",
        "moment_origin_m": origin.tolist(), "free_translation_count": int(free.sum()),
        "effective_rank": rank, "mechanism_count": mechanisms, "self_stress_count": len(members) - rank,
        "effective_stiffness_eigenvalues_N_per_m": (singular[:rank]**2).tolist(),
        "load_outside_effective_space_squared_N2": squared_residual,
    }
    if mechanisms and np.sqrt(squared_residual) > norm * rank_rtol * 32:
        result["status"] = "loaded_mechanism"
        return result

    trace = np.zeros(3 * len(nodes))
    trace[free] = modes @ (modal_load / singular[:rank]**2)
    weighted_force = right[:rank].T @ (modal_load / singular[:rank])
    axial_force = weighted_force * root_stiffness
    reactions = np.zeros(3 * len(nodes))
    reactions[fixed] = (compatibility.T @ axial_force - applied.ravel())[fixed]
    zeros = np.zeros_like(positions)
    independent = field_results(trace.reshape(-1, 3), reactions.reshape(-1, 3), zeros,
                                stiffness, compatibility, sections, nodes, members, positions, origin, applied, fixed)
    projected = np.array(list(independent["member_axial_force_N"].values()))
    independent["maximum_complementary_energy_force_difference_N"] = float(np.max(np.abs(projected - axial_force)))
    result.update(status="solved_in_effective_space" if mechanisms else "solved", independent=independent)
    if "cwr_fields" in request:
        fields = request["cwr_fields"]
        displacement = vectors(fields["displacements_m"], nodes, "CWR translations in metres", complete=True)
        reactions = vectors(fields["reactions_N"], nodes, "CWR reactions in newtons", complete=True)
        moments = vectors(fields["reaction_moments_Nm"], nodes, "CWR reaction couples in newton metres", complete=True)
        native = field_results(displacement, reactions, moments, stiffness, compatibility, sections,
                               nodes, members, positions, origin, applied, fixed)
        native["force_difference_from_independent_N"] = {
            label: force - independent["member_axial_force_N"][label]
            for label, force in native["member_axial_force_N"].items()
        }
        result["native_cwr_projection"] = native
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = args.request.read_bytes()
    result = solve(json.loads(data.decode("utf-8-sig")))
    result["request_sha256"] = hashlib.sha256(data).hexdigest()
    with args.output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return 3 if result["status"] == "loaded_mechanism" else 0


if __name__ == "__main__":
    raise SystemExit(main())
