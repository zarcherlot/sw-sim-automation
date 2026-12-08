"""Audit independent finite-rotation section fields on a reopened beam chain."""

import argparse
import json
from pathlib import Path

import numpy as np
from scipy.integrate import solve_ivp
from scipy.interpolate import CubicSpline
from scipy.spatial.transform import Rotation

from ccx_static_evidence import digest
from geostar_beam_history import require, validate_chain


def read_input(request_path, entry):
    path = (request_path.parent / entry["path"]).resolve(strict=True)
    pin = digest(path)
    require(pin == entry["sha256"].lower(), f"SHA-256 mismatch for {path}")
    return path, {"path": path.as_posix(), "sha256": pin}


def ids(values):
    require(np.isfinite(values).all() and np.all(values > 0) and np.all(values == values.astype(np.int64)),
            "Expected positive integer mesh identifiers")
    return values.astype(np.int64)


def chain_geometry(node_path, element_path, support, tip):
    node_rows = np.loadtxt(node_path, delimiter=",", ndmin=2)
    element_rows = np.loadtxt(element_path, delimiter=",", ndmin=2)
    require(node_rows.shape[1] == 4 and element_rows.shape[1] >= 4 and np.isfinite(node_rows).all(),
            "Expected node ID and metre XYZ plus element ID, two end IDs and an orientation ID")
    node_ids = ids(node_rows[:, 0])
    slots = ids(element_rows[:, :4])
    nodes = {i: p for i, p in zip(node_ids, node_rows[:, 1:], strict=True)}
    elements = {i: (a, b, orientation) for i, a, b, orientation in slots}
    require(len(nodes) == len(node_ids) and len(elements) == len(slots), "Duplicate native mesh identifiers")
    chain, orientation_nodes = validate_chain(nodes, elements, support, tip)
    guide = {frozenset((a, b)): nodes[orient] for a, b, orient in elements.values()}
    guides = np.array([guide[frozenset(endpoints)] for endpoints in zip(chain[:-1], chain[1:], strict=True)])
    return np.array(chain), np.array([nodes[i] for i in chain]), guides, len(orientation_nodes)


def undeformed_frames(reference, guide_points):
    delta = np.diff(reference, axis=0)
    lengths = np.linalg.norm(delta, axis=1)
    require(np.all(lengths > 0), "Beam intervals must have positive length")
    d3 = delta / lengths[:, None]
    offset = guide_points - (reference[:-1] + reference[1:]) / 2
    transverse = offset - (offset * d3).sum(axis=1)[:, None] * d3
    radii = np.linalg.norm(transverse, axis=1)
    require(np.all(radii > 1e-10 * np.maximum(lengths, np.linalg.norm(offset, axis=1))),
            "Degenerate section orientation guide")
    d1 = transverse / radii[:, None]
    d2 = np.cross(d3, d1)
    return lengths, np.stack((d1, d2, d3), axis=2)


def vector_rows(path, chain):
    names = ("parameter", "force_N", "station_ids", "reference_position_m", "displacement_m",
             "relative_quaternion_wxyz", "section_moment_Nm")
    with np.load(path, allow_pickle=False) as data:
        require(all(name in data for name in names), "Incomplete raw beam field archive")
        time, force, station_ids, reference, u, quaternion, moment = (data[name] for name in names)
    require(time.ndim == 1 and len(time) >= 2 and np.all(np.diff(time) > 0),
            "The load parameter must increase across two or more saved states")
    require(np.array_equal(ids(station_ids), chain), "Field station IDs do not follow the reopened physical chain")
    frames, stations = len(time), len(chain)
    require(force.shape == (frames, 3) and reference.shape == (stations, 3) and
            u.shape == (frames, stations, 3) and quaternion.shape == (frames, stations, 4) and moment.shape == u.shape,
            "Unexpected beam field array dimensions")
    require(all(np.isfinite(a).all() for a in (time, force, reference, u, quaternion, moment)),
            "Beam fields contain nonfinite values")
    require(not np.any(force[0]), "External work requires an unloaded initial saved state")
    return time, force, reference, u, quaternion, moment


def propagate(start, quaternions, tip, force, basis, length, stiffness_force, stiffness_moment):
    """Integrate each material interval from its archived left end, with the observed tip force and position."""
    initial = np.c_[start, quaternions, np.zeros(len(start))]

    def rhs(t, values):
        state = values.reshape(initial.shape)
        position, q = state[:, :3], state[:, 3:7]
        current = Rotation.from_quat(q, scalar_first=True).as_matrix() @ basis
        n = np.einsum("nji,j->ni", current, force)
        m = np.einsum("nji,nj->ni", current, np.cross(tip - position, force))
        strain = n / stiffness_force
        curvature = m / stiffness_moment
        tangent = np.einsum("nij,nj->ni", current, strain + [0., 0., 1.])
        spin = np.einsum("nij,nj->ni", basis, curvature)
        dq = 0.5 * np.c_[-np.sum(q[:, 1:] * spin, axis=1),
                         q[:, :1] * spin + np.cross(q[:, 1:], spin)]
        energy = 0.5 * np.sum(n * strain + m * curvature, axis=1)
        return (length[:, None] * np.c_[tangent, dq, energy]).ravel()

    solved = solve_ivp(rhs, (0., 1.), initial.ravel(), method="DOP853", rtol=2e-9, atol=2e-12)
    require(solved.success, f"Director integration failed: {solved.message}")
    end = solved.y[:, -1].reshape(initial.shape)
    return end[:, :3], Rotation.from_quat(end[:, 3:7], scalar_first=True), float(end[:, 7].sum())


def finite_positive_vector(values, length, name):
    array = np.asarray(values, dtype=float)
    require(array.shape == (length,) and np.isfinite(array).all() and np.all(array > 0),
            f"Expected {length} positive finite {name} values")
    return array


def audit(request_path):
    request = json.loads(request_path.read_text(encoding="utf-8-sig"))
    require(request.get("schema_version") == 1, "Expected chord beam field schema_version 1")
    pinned = {key: read_input(request_path, request[key]) for key in ("nodes", "elements", "fields")}
    support, tip = (request[key] for key in ("clamped_node", "loaded_node"))
    require(type(support) is int and type(tip) is int, "Support and load joints must have native integer IDs")
    chain, native, guides, auxiliary = chain_geometry(pinned["nodes"][0], pinned["elements"][0], support, tip)
    time, force, reference, u, quaternion, stored_moment = vector_rows(pinned["fields"][0], chain)
    kt = finite_positive_vector(request["section_force_stiffness_N"], 3, "section force stiffness")
    kr = finite_positive_vector(request["section_moment_stiffness_Nm2"], 3, "section moment stiffness")
    lengths, basis = undeformed_frames(reference, guides)
    # End-force work along the archived path with piecewise-linear force between frames.
    tip_u = u[:, -1]
    integrated_u = CubicSpline(time, tip_u, axis=0).antiderivative()(time)
    force_slope = np.diff(force, axis=0) / np.diff(time)[:, None]
    work = (force * tip_u).sum(axis=1) - np.r_[0., np.cumsum((force_slope * np.diff(integrated_u, axis=0)).sum(axis=1))]
    results = []
    for index, q in enumerate(quaternion):
        f = force[index]
        cur = reference + u[index]
        rotation = Rotation.from_quat(q, scalar_first=True)
        moment = np.cross(cur[-1] - cur, f)
        next_position, next_rotation, energy = propagate(cur[:-1], q[:-1], cur[-1], f, basis, lengths, kt, kr)
        results.append({
            "parameter": float(time[index]), "end_force_N": f.tolist(),
            "tip_displacement_m": u[index, -1].tolist(),
            "root_reaction_force_N": (-f).tolist(), "root_reaction_moment_Nm": (-moment[0]).tolist(),
            "max_moment_readback_gap_Nm": float(np.linalg.norm(stored_moment[index] - moment, axis=1).max()),
            "max_interval_translation_gap_m": float(np.linalg.norm(cur[1:] - next_position, axis=1).max()),
            "max_interval_rotation_gap_rad": float((next_rotation.inv() * rotation[1:]).magnitude().max()),
            "stored_root_displacement_m": float(np.linalg.norm(u[index, 0])),
            "stored_root_rotation_rad": float(rotation[0].magnitude()),
            "max_quaternion_norm_gap": float(np.max(np.abs(np.linalg.norm(q, axis=1) - 1))),
            "section_energy_J": energy, "applied_end_force_work_J": float(work[index]),
        })
    final_energy = results[-1]["section_energy_J"]
    require(final_energy > 0, "Final state needs positive section energy for the work check")
    checks = {"max_reference_position_gap_m": float(np.linalg.norm(reference - native, axis=1).max())}
    for key in ("max_moment_readback_gap_Nm", "max_interval_translation_gap_m", "max_interval_rotation_gap_rad",
                "stored_root_displacement_m", "stored_root_rotation_rad", "max_quaternion_norm_gap"):
        checks[key] = max(r[key] for r in results)
    checks["final_work_energy_relative_gap"] = abs(work[-1] - final_energy) / final_energy
    raw_limits = request["limits"]
    require(raw_limits.keys() == checks.keys(), "Supply a numerical bound for each documented engineering check")
    values = finite_positive_vector([raw_limits[key] for key in checks], len(checks), "engineering bound")
    gates = {key: {"value": float(value), "limit": float(bound), "passed": bool(value <= bound)}
             for (key,value), bound in zip(checks.items(), values, strict=True)}
    for source, pin in pinned.values():
        require(digest(source) == pin["sha256"], f"Input changed during field audit: {source}")
    return {
        "schema": "nonlinear-beam-chord-field-audit/1", "inputs": {key: pair[1] for key,pair in pinned.items()},
        "sections_checked": len(time) * len(chain), "stations": len(chain), "frames": len(time),
        "orientation_nodes_excluded_from_fields": auxiliary, "clamped_node": support, "loaded_node": tip,
        "undeformed_chain_length_m": float(lengths.sum()), "checks": gates,
        "passed": all(check["passed"] for check in gates.values()), "history": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        record = audit(args.request)
        with args.output.open("x", encoding="utf-8", newline="\n") as file:
            json.dump(record, file, indent=2, allow_nan=False)
            file.write("\n")
        print(f'{record["sections_checked"]} section states checked. Engineering checks passed: {record["passed"]}')
        if not record["passed"]:
            parser.exit(2, "One or more raw field audit bounds were exceeded. See the saved record.\n")
    except (KeyError, TypeError, ValueError, OSError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
