"""Transfer a centered cylindrical laminate and an axial rim load to CalculiX S6."""

import argparse
from pathlib import Path
import re

import numpy as np

from ccx_static_evidence import cells, keyword_blocks, number
from modal_ccx import digest, read, require, write
from shell_buckling import EDGES, GEOMETRY_TOL_M, QUADRATURE, read_triangles, shape


CONSTANTS = ("E1_Pa", "E2_Pa", "E3_Pa", "nu12", "nu13", "nu23", "G12_Pa", "G13_Pa", "G23_Pa")
TRANSFER_SCHEMA = "cylindrical-composite-s6-transfer/1"
DECK_INCLUDES = ("MODEL.INC", "LOAD.INC")


def vector(values):
    value = np.asarray(values, dtype=float)
    require(value.shape == (3,) and np.isfinite(value).all(), "Expected a finite three-component vector.")
    return value


def normed(value):
    lengths = np.linalg.norm(value, axis=-1, keepdims=True)
    require(np.isfinite(lengths).all() and np.all(lengths > 0), "Degenerate cylinder, tangent, or shell normal.")
    return value / lengths


def radial_and_station(points, axis_point, axis):
    relative = points - axis_point
    axial = relative @ axis
    return relative - axial[..., None] * axis, axial


def element_basis(points, cylinder):
    """Return the native outward shell normal and the projected, signed CAD zero axis."""
    axis = normed(vector(cylinder["axis_direction"]))
    axis_point = vector(cylinder["axis_point_m"])
    radius = number(str(cylinder["radius_m"]))
    require(radius > 0, "Cylinder radius must be positive.")
    coordinates, _ = radial_and_station(points, axis_point, axis)
    max_radial_error = float(np.max(np.abs(np.linalg.norm(coordinates, axis=-1) - radius)))
    require(max_radial_error <= GEOMETRY_TOL_M, "Reopened nodes are outside the checked cylinder.")
    ref, _ = radial_and_station(vector(cylinder["zero_reference_point_m"]), axis_point, axis)
    require(abs(np.linalg.norm(ref) - radius) <= GEOMETRY_TOL_M,
            "The saved zero-direction sample must lie on the checked cylinder.")
    zero = normed(vector(cylinder["zero_reference_tangent"]))
    circumferential = np.cross(axis, normed(ref))
    axial_dot, circumferential_dot = float(zero @ axis), float(zero @ circumferential)
    require(max(abs(axial_dot), abs(circumferential_dot)) >= 1 - 1e-8,
            "Only a verified axial or circumferential zero reference on one cylindrical face is supported.")

    values, derivative = shape(np.ones(3) / 3, 6)
    center = values @ points
    outward, _ = radial_and_station(center, axis_point, axis)
    outward = normed(outward)
    gradients = derivative.T @ points
    normal = normed(np.cross(gradients[:, 0], gradients[:, 1]))
    normal_cosine = np.einsum("ij,ij->i", normal, outward)
    require(np.min(normal_cosine) > .995, "The Tri6 winding does not give the independently checked outward normal.")

    axial_reference = abs(axial_dot) > abs(circumferential_dot)
    tangent = (np.broadcast_to(np.sign(axial_dot) * axis, normal.shape) if axial_reference
               else np.sign(circumferential_dot) * np.cross(axis, outward))
    tangent = normed(tangent - np.sum(tangent * normal, axis=1)[:, None] * normal)
    return normal, tangent, {
        "zero_direction": "axial" if axial_reference else "circumferential",
        "native_winding": "outward", "min_outward_normal_cosine": float(np.min(normal_cosine)),
        "max_mesh_radius_error_m": max_radial_error, "zero_reference_point_m": cylinder["zero_reference_point_m"],
        "signed_zero_reference_tangent": zero.tolist(), "source": cylinder["orientation_source"],
    }


def section(plies, material, angle_sign):
    """Compute classical plane-stress ABD in N/mm, N and N mm from bottom to top."""
    require(type(angle_sign) is int and angle_sign in (-1, 1), "Supply a verified ply angle sense of +1 or -1.")
    constants = np.array([number(str(material[key])) for key in CONSTANTS])
    e1, e2, e3, nu12, nu13, nu23, g12, g13, g23 = constants
    require(np.all(constants[[0, 1, 2, 6, 7, 8]] > 0), "Missing or invalid 3-D lamina stiffness.")
    compliance = np.array([[1/e1, -nu12/e1, -nu13/e1], [-nu12/e1, 1/e2, -nu23/e2],
                           [-nu13/e1, -nu23/e2, 1/e3]])
    require(np.linalg.eigvalsh(compliance)[0] > 0, "The orthotropic lamina compliance is not positive definite.")

    thicknesses = np.array([number(str(ply["thickness_mm"])) for ply in plies])
    require(len(thicknesses) >= 2 and np.all(thicknesses > 0), "Expected at least two positive lamina thicknesses.")
    angles = [angle_sign * number(str(ply["angle_deg"])) for ply in plies]
    z = np.r_[0., np.cumsum(thicknesses)] - thicknesses.sum() / 2
    q = np.zeros((3, 3))
    q[:2, :2] = np.linalg.inv(compliance[:2, :2]) / 1e6
    q[2, 2] = g12 / 1e6
    a, b, d = np.zeros((3, 3, 3))
    for k, angle in enumerate(angles):
        c, s = np.cos(np.deg2rad(angle)), np.sin(np.deg2rad(angle))
        transform = np.array([[c*c, s*s, c*s], [s*s, c*c, -c*s], [-2*c*s, 2*c*s, c*c-s*s]])
        rotated = transform.T @ q @ transform
        a += rotated * (z[k+1] - z[k])
        b += rotated * (z[k+1]**2 - z[k]**2) / 2
        d += rotated * (z[k+1]**3 - z[k]**3) / 3
    return constants, list(zip(thicknesses, angles)), {
        "thickness_mm": float(thicknesses.sum()), "A_N_per_mm": a.tolist(), "B_N": b.tolist(), "D_N_mm": d.tolist(),
        "plies_bottom_to_top": [{"thickness_mm": float(t), "angle_deg": angle} for t, angle in zip(thicknesses, angles)],
        "positive_angle_sense_about_outward_normal": angle_sign,
    }


def exterior_edges(indices):
    rows = np.concatenate([indices[:, [i, j, k + 3]] for k, (i, j) in enumerate(EDGES)])
    rows[:, :2].sort(axis=1)
    edges, occurrences = np.unique(rows, axis=0, return_counts=True)
    require(len(np.unique(edges[:, :2], axis=0)) == len(edges) and np.max(occurrences) <= 2,
            "The Tri6 mesh has nonconforming midsides or a nonmanifold edge.")
    return edges[occurrences == 1]


def rim(boundary, stations, xyz, target, cad_length):
    edges = boundary[np.all(np.abs(stations[boundary] - target) <= GEOMETRY_TOL_M, axis=1)]
    require(edges.size > 0, "The measured axial station does not contain a native exterior rim.")
    corners, counts = np.unique(edges[:, :2], return_counts=True)
    ends = corners[counts == 1]
    require(len(ends) == 2 and np.max(counts) <= 2, "Expected one open circular rim without branching.")
    links = {int(node): [] for node in corners}
    for start, finish in edges[:, :2]:
        links[start].append(finish)
        links[finish].append(start)
    seen = {ends[0]}
    stack = [ends[0]]
    while stack:
        for node in links[stack.pop()]:
            if node not in seen:
                seen.add(node)
                stack.append(node)
    require(len(seen) == len(links), "The loaded or opposite rim has disconnected segments.")

    # Curve-length weights include the actual parabolic midsides.
    weights = np.zeros(len(xyz))
    abscissas, gauss_weights = np.polynomial.legendre.leggauss(6)
    for p, w in zip(abscissas, gauss_weights):
        shape_1d = np.array([p * (p - 1) / 2, p * (p + 1) / 2, 1 - p*p])
        dshape = np.array([p - .5, p + .5, -2*p])
        arc = np.linalg.norm(dshape @ xyz[edges], axis=1) * w
        np.add.at(weights, edges.ravel(), (arc[:, None] * shape_1d).ravel())
    length = float(weights.sum())
    require(cad_length > 0 and np.isclose(length, cad_length, rtol=5e-5, atol=GEOMETRY_TOL_M),
            "Integrated rim length does not match the audited CAD arc.")
    nodes = np.unique(edges)
    require(np.min(weights[nodes]) > 0, "Unexpected nonpositive nodal line-load weight.")
    return nodes, weights / length, length


def axial_load(xyz, indices, cylinder, spec):
    axis = normed(vector(cylinder["axis_direction"]))
    axis_point = vector(cylinder["axis_point_m"])
    _, stations = radial_and_station(xyz, axis_point, axis)
    loaded_station = number(str(spec["loaded_station_m"]))
    opposite_station = number(str(spec["opposite_station_m"]))
    require(abs(loaded_station - opposite_station) > GEOMETRY_TOL_M and
            np.allclose(sorted((loaded_station, opposite_station)), [stations.min(), stations.max()],
                        atol=GEOMETRY_TOL_M, rtol=0),
            "The loaded and opposite stations must be the two ends of this cylinder.")
    force = vector(spec["global_force_N"])
    signed_axial = float(force @ axis)
    magnitude = float(np.linalg.norm(force))
    require(magnitude > 0 and np.linalg.norm(force - signed_axial * axis) <= 1e-8 * magnitude
            and signed_axial * (opposite_station - loaded_station) > 0,
            "The reference force must be axial compression toward the opposite rim.")
    boundary = exterior_edges(indices)
    loaded, distribution, length = rim(boundary, stations, xyz, loaded_station, spec["loaded_arc_length_m"])
    opposite, _, opposite_length = rim(boundary, stations, xyz, opposite_station, spec["opposite_arc_length_m"])
    nodal = distribution[:, None] * force
    return loaded, opposite, nodal, {
        "source": spec["source"], "loaded_station_m": loaded_station, "opposite_station_m": opposite_station,
        "loaded_mesh_arc_length_m": length, "opposite_mesh_arc_length_m": opposite_length,
        "requested_force_N": force.tolist(), "assembled_force_N": nodal.sum(axis=0).tolist(),
        "assembled_moment_about_global_origin_Nm": np.cross(xyz, nodal).sum(axis=0).tolist(),
        "axis_direction": axis.tolist(), "signed_force_along_axis_N": signed_axial,
        "force_magnitude_N": magnitude, "loaded_nodes": len(loaded), "opposite_nodes": len(opposite),
    }


def validated_sets(ids, extra):
    sets = {}
    for name, values in extra.items():
        require(name == name.upper() and re.fullmatch(r"[A-Z][A-Z_0-9]{0,59}", name)
                and name not in ("ALLMID", "LOADED", "OPPOSITE") and len(values)
                and all(type(value) is int for value in values) and len(set(values)) == len(values)
                and np.isin(values, ids).all(), f"Invalid audited node set {name}.")
        sets[name] = sorted(values)
    return sets


def write_model(path, ids, xyz, elements, sets, constants, density, section_rows, normal, zero):
    offsets = {angle: i for i, angle in enumerate(sorted({angle for _, angle in section_rows}))}
    perpendicular = np.cross(normal, zero)
    orientations = {}
    for angle in offsets:
        c, s = np.cos(np.deg2rad(angle)), np.sin(np.deg2rad(angle))
        fiber = c * zero + s * perpendicular
        orientations[angle] = np.hstack((fiber, np.cross(normal, fiber)))

    with path.open("w", encoding="ascii", newline="\n") as out:
        out.write("*NODE,NSET=ALLMID\n")
        for node, point in zip(ids, xyz * 1000):
            out.write(f"{node}," + ",".join(f"{x:.12g}" for x in point) + "\n")
        out.write("*ELEMENT,TYPE=S6,ELSET=ALLELEMS\n")
        for eid, conn in elements:
            out.write(",".join(map(str, [eid, *conn])) + "\n")
        for name, members in sets.items():
            out.write(f"*NSET,NSET={name}\n")
            for i in range(0, len(members), 16):
                out.write(",".join(map(str, members[i:i+16])) + "\n")
        values = constants / [1e6, 1e6, 1e6, 1, 1, 1, 1e6, 1e6, 1e6]
        out.write("*MATERIAL,NAME=UD\n*ELASTIC,TYPE=ENGINEERING CONSTANTS\n")
        out.write(",".join(f"{x:.12g}" for x in values[:8]) + f"\n{values[8]:.12g}\n")
        if density is not None:
            out.write(f"*DENSITY\n{density * 1e-12:.12g}\n")
        for i, (eid, _) in enumerate(elements):
            out.write(f"*ELSET,ELSET=E{eid}\n{eid}\n")
            for angle, index in offsets.items():
                line = ",".join(f"{x:.11g}" for x in orientations[angle][i])
                out.write(f"*ORIENTATION,NAME=O{eid}_{index},SYSTEM=RECTANGULAR\n{line}\n")
            out.write(f"*SHELL SECTION,ELSET=E{eid},COMPOSITE,OFFSET=0\n")
            for thickness, angle in section_rows:
                out.write(f"{thickness:.12g},,UD,O{eid}_{offsets[angle]}\n")


def prepare(mesh_dir, input_path, out):
    spec = read(input_path)
    source_keys = (spec["ply_source"], spec["material_source"], spec["through_thickness_source"],
                   spec["cylinder"]["orientation_source"], spec["axial_load"]["source"])
    require(all(isinstance(item, str) and item.strip() for item in source_keys),
            "Material, laminate, orientation, force and through-thickness sources are required.")
    require(spec["mesh"]["element_slots"] == 6 and spec["shell_offset"] == 0,
            "The transfer requires high-quality Tri6 and a centered shell.")
    ids, xyz, elements, _ = read_triangles(mesh_dir, spec["mesh"], "shell")
    require(all(eid > 0 for eid, _ in elements), "Unexpected element numbering.")
    indices = np.searchsorted(ids, np.asarray([row for _, row in elements]))
    points = xyz[indices]
    normal, zero, axes = element_basis(points, spec["cylinder"])
    constants, ply_rows, abd = section(spec["plies_bottom_to_top"], spec["engineering_constants"],
                                       spec["ply_angle_sense"])
    loaded, opposite, nodal, force = axial_load(xyz, indices, spec["cylinder"], spec["axial_load"])
    sets = {"LOADED": ids[loaded], "OPPOSITE": ids[opposite], **validated_sets(ids, spec.get("node_sets", {}))}
    density = spec.get("density_kg_per_m3")
    require(density is None or (np.isfinite(density) and density > 0), "Density must be positive when supplied.")
    area = 0.
    for bary, weight in QUADRATURE:
        _, derivative = shape(np.asarray(bary), 6)
        gradients = derivative.T @ points
        area += weight * np.linalg.norm(np.cross(gradients[:, 0], gradients[:, 1]), axis=1).sum()
    out.mkdir()
    write_model(out / "model.inc", ids, xyz, elements, sets, constants, density, ply_rows, normal, zero)
    with (out / "load.inc").open("w", encoding="ascii", newline="\n") as f:
        f.write("*CLOAD\n")
        for row, component in zip(*np.nonzero(nodal)):
            f.write(f"{ids[row]},{component+1},{nodal[row, component]:.14g}\n")
    evidence = {"schema": TRANSFER_SCHEMA, "deck_units": "mm, N, MPa, tonne",
                "spec_sha256": digest(input_path), "mesh": spec["mesh"], "axis": axes, "laminate": abd,
                "ply_source": source_keys[0], "material_source": source_keys[1],
                "through_thickness_source": source_keys[2], "axial_load": force,
                "area_m2": float(area), "node_sets": {name: len(s) for name, s in sets.items()},
                "model_sha256": digest(out / "model.inc"), "load_sha256": digest(out / "load.inc")}
    write(out / "transfer.json", evidence)
    return evidence


def positive_factors(path, count):
    lines = path.read_text(encoding="ascii").splitlines()
    marker = "B U C K L I N G   F A C T O R   O U T P U T"
    starts = [i for i, line in enumerate(lines) if marker in line]
    require(len(starts) == 1, "Expected one CalculiX buckling factor table.")
    mode, previous = {}, 0
    for line in lines[starts[0]+1:]:
        pair = re.fullmatch(r"\s*(\d+)\s+([-+\d.EeDd]+)\s*", line)
        if mode and pair is None:
            break
        if pair is None:
            continue
        index = int(pair[1])
        require(index == previous + 1, "CalculiX factor table has missing or repeated mode ranks.")
        mode[index] = number(pair[2])
        previous = index
    positives = sorted((value, index) for index, value in mode.items() if value > 0)
    require(len(positives) >= count, "Too few positive factors for the requested rank comparison.")
    return positives[:count]


def scaling_run(folder, count):
    evidence = read(folder / "transfer.json")
    require(evidence["schema"] == TRANSFER_SCHEMA and digest(folder / "model.inc") == evidence["model_sha256"]
            and digest(folder / "load.inc") == evidence["load_sha256"], "Transferred input fingerprints differ.")
    blocks = list(keyword_blocks((folder / "buckling.inp").read_text(encoding="ascii").splitlines()))
    includes = tuple(options.get("INPUT") for name, options, _ in blocks if name == "INCLUDE")
    keywords = [name for name, _, _ in blocks]
    steps = [options for name, options, _ in blocks if name == "STEP"]
    allowed = {"HEADING", "INCLUDE", "BOUNDARY", "STEP", "BUCKLE", "NODE PRINT", "END STEP"}
    require(includes == DECK_INCLUDES and not (set(keywords) - allowed) and keywords.count("BUCKLE") == 1
            and keywords.count("END STEP") == 1 and len(steps) == 1 and
            "PERTURBATION" not in steps[0] and steps[0].get("NLGEOM", "NO") == "NO",
            "Use one unperturbed proportional buckling step with the pinned geometry and load includes.")
    start = keywords.index("STEP")
    include_indexes = [i for i, name in enumerate(keywords) if name == "INCLUDE"]
    require(include_indexes[0] < start < keywords.index("BUCKLE") < include_indexes[1] < keywords.index("END STEP"),
            "The reference load must be active inside the buckling step.")
    for name, _, rows in blocks:
        if name == "BOUNDARY":
            require(all(len(row) in (2, 3) or (len(row) == 4 and number(row[3]) == 0)
                        for row in map(cells, rows)), "A prescribed displacement needs separate load scaling.")
    stdout = (folder / "buckling.stdout").read_text(encoding="utf-8", errors="replace")
    require("Job finished" in stdout and "*ERROR" not in stdout.upper(), "Missing successful solver output.")
    (label, options, rows), = keyword_blocks((folder / "load.inc").read_text(encoding="ascii").splitlines())
    require(label == "CLOAD" and not options, "Expected a single explicit uniform-dead-load include.")
    loads = {}
    for node, dof, value in map(cells, rows):
        key = int(node), int(dof)
        require(key[0] > 0 and 1 <= key[1] <= 3 and key not in loads, "Invalid repeated or nontranslational load.")
        loads[key] = number(value)
    resultant = np.array([sum(value for (_, dof), value in loads.items() if dof == i) for i in (1, 2, 3)])
    require(np.allclose(resultant, evidence["axial_load"]["requested_force_N"], atol=1e-8, rtol=1e-12),
            "The actual deck load differs from the requested signed force vector.")
    return evidence, loads, float(np.linalg.norm(resultant)), positive_factors(folder / "buckling.dat", count)


def check_scale(left, right, count, tolerance):
    require(count > 0 and np.isfinite(tolerance) and tolerance > 0, "Specify a positive rank count and screening tolerance.")
    first, load1, norm1, x = scaling_run(left, count)
    second, load2, norm2, y = scaling_run(right, count)
    require(first["model_sha256"] == second["model_sha256"] and
            digest(left / "buckling.inp") == digest(right / "buckling.inp"), "Mesh, section or buckling step differs.")
    require(norm1 > 0 and norm2 > 0 and not np.isclose(norm1, norm2, rtol=1e-8, atol=0),
            "Use two distinct nonzero reference forces.")
    ratio = norm2 / norm1
    require(load1.keys() == load2.keys()
            and np.allclose([load2[key] for key in load1], [ratio * value for value in load1.values()], rtol=1e-11, atol=0),
            "Actual signed nodal force patterns are not proportional.")
    rows = [{"rank": k, "first_solver_mode": left_id, "second_solver_mode": right_id,
             "first_factor": a, "second_factor": b, "first_critical_N": a*norm1, "second_critical_N": b*norm2,
             "relative_difference": abs(a*norm1/(b*norm2)-1)}
            for k, ((a, left_id), (b, right_id)) in enumerate(zip(x, y), 1)]
    maximum = max(row["relative_difference"] for row in rows)
    return {"comparison_basis": "ascending positive-load ranks on the same model and supports",
            "force_scale": ratio, "first_reference_force_N": norm1, "second_reference_force_N": norm2,
            "ranks": rows, "max_relative_difference": maximum,
            "screening_relative_tolerance": tolerance, "screening_met": maximum <= tolerance}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    build = commands.add_parser("prepare")
    build.add_argument("mesh_dir", type=Path)
    build.add_argument("input", type=Path)
    build.add_argument("output", type=Path)
    scale = commands.add_parser("check-scale")
    scale.add_argument("first_run", type=Path)
    scale.add_argument("second_run", type=Path)
    scale.add_argument("output", type=Path)
    scale.add_argument("--positive-modes", type=int, required=True)
    scale.add_argument("--relative-tolerance", type=float, required=True)
    args = cli.parse_args()
    if args.action == "prepare":
        prepare(args.mesh_dir, args.input, args.output)
        return 0
    result = check_scale(args.first_run, args.second_run, args.positive_modes, args.relative_tolerance)
    write(args.output, result)
    return 0 if result["screening_met"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
