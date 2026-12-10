"""Independent modal analysis of straight square beams on archived native line elements."""

from pathlib import Path
import math
import platform

import numpy as np
from numpy.polynomial.legendre import leggauss
import scipy
from scipy import sparse
from scipy.linalg import eigh, null_space, svdvals
from scipy.sparse.linalg import eigsh

from modal_ccx import axis_of, load_mesh, read, reference_basis, require, write


XY_DOFS = (0, 1, 5)
NORMAL_DOFS = (2, 3, 4)


def beam_matrices(length, young, shear, density, area, inertia, torsion):
    """Euler-Bernoulli stiffness, consistent translational mass and torsional rotary mass."""
    stiffness = np.zeros((12, 12))
    mass = np.zeros_like(stiffness)
    stations, weights = leggauss(4)
    for station, weight in zip(stations, weights):
        x = 0.5 * (station + 1)
        dvol = 0.5 * length * weight
        linear = np.array([1 - x, x])
        derivative = np.array([-1, 1]) / length
        for indices, stiffness_scale, mass_scale in [
            ([0, 6], young * area, density * area),
            ([3, 9], shear * torsion, 2 * density * inertia),
        ]:
            key = np.ix_(indices, indices)
            stiffness[key] += stiffness_scale * np.outer(derivative, derivative) * dvol
            mass[key] += mass_scale * np.outer(linear, linear) * dvol

        shape = np.array([1 - 3*x*x + 2*x**3, length*(x - 2*x*x + x**3),
                          3*x*x - 2*x**3, length*(-x*x + x**3)])
        curvature = np.array([-6 + 12*x, length*(-4 + 6*x),
                               6 - 12*x, length*(-2 + 6*x)]) / length**2
        for indices, sign in [([1, 5, 7, 11], 1), ([2, 4, 8, 10], -1)]:
            direction = np.array([1, sign, 1, sign])
            key = np.ix_(indices, indices)
            stiffness[key] += young * inertia * np.outer(curvature * direction, curvature * direction) * dvol
            mass[key] += density * area * np.outer(shape * direction, shape * direction) * dvol
    return stiffness, mass


def cad_section_inertias(bodies, points, rows, area, cad_area, inertia, perimeter, *,
                         inertia_tolerance, perimeter_tolerance):
    starts = np.array([points[row[1]] for row in rows])
    ends = np.array([points[row[2]] for row in rows])
    vectors = ends - starts
    lengths = np.linalg.norm(vectors, axis=1)
    directions = vectors / lengths[:, None]
    result = []
    for body in bodies:
        label = f" ({body['Name']})" if body.get("Name") else ""
        measured = np.asarray(body.get("unit_density_mass_properties"), dtype=float)
        require(measured.shape == (12,) and np.isfinite(measured).all() and measured[3] > 0 and measured[4] > 0,
                "Re-export CAD mass properties for every solid beam body." + label)
        xx, yy, zz, xy, zx, yz = measured[6:]
        tensor = np.array([[xx, xy, zx], [xy, yy, yz], [zx, yz, zz]])
        minimum_moment = np.linalg.eigvalsh(tensor)[0]
        require(minimum_moment > 0, "CAD centroidal inertia tensor must be positive definite." + label)
        delta = measured[:3] - starts
        along = np.einsum("ij,ij->i", delta, directions)
        offset = delta - along[:, None] * directions
        # A slender member's longitudinal direction minimizes its centroidal inertia.
        # Allow a trimmed member's centroid to be offset only within the same inertia budget.
        axis_budget = .025 * minimum_moment
        projected_moments = np.einsum("ij,jk,ik->i", directions, tensor, directions)
        parallel_axis_shift = measured[3] * np.einsum("ij,ij->i", offset, offset)
        candidates = np.flatnonzero((along >= -1e-6) & (along <= lengths + 1e-6) &
                                    (projected_moments - minimum_moment + parallel_axis_shift <= axis_budget))
        require(len(candidates) > 0, "No mesh axis matches the CAD centroid and longitudinal inertia. Check the section and line mesh." + label)
        first = candidates[0]
        axis, transverse_y, transverse_z = beam_basis(directions[first])
        lateral = np.cross(starts[candidates] - starts[first], axis)
        require(np.allclose(abs(directions[candidates] @ axis), 1, atol=1e-8, rtol=0)
                and np.all(np.linalg.norm(lateral, axis=1) <= 1e-6),
                "Multiple mesh axes match the CAD member. Supply an unambiguous line mesh." + label)
        length = measured[3] / area
        polar = float(axis @ tensor @ axis) / length
        require(math.isclose(2 * inertia, polar, rel_tol=inertia_tolerance),
                "CAD polar inertia disagrees with the specified square section.")
        # The common longitudinal contribution cancels in the transverse eigenvalue gap.
        # Recover both section moments from that gap and their sum, the polar moment.
        transverse = np.stack([transverse_y, transverse_z])
        block = transverse @ tensor @ transverse.T
        gap = math.hypot(block[0, 0] - block[1, 1], 2 * block[0, 1]) / length
        principal = ((polar - gap) / 2, (polar + gap) / 2)
        require(gap <= .025 * polar and all(math.isclose(inertia, value, rel_tol=inertia_tolerance)
                                            for value in principal),
                "CAD principal bending inertias disagree with the specified square section.")
        lateral_area = measured[4] - 2 * cad_area
        equivalent_perimeter = lateral_area / (measured[3] / cad_area)
        require(math.isclose(perimeter, equivalent_perimeter, rel_tol=perimeter_tolerance),
                "CAD lateral surface area disagrees with the specified square section perimeter.")
        result.append({"body": body.get("Name"), "neutral_axis": axis.tolist(),
                       "centroid_offset_m": float(np.linalg.norm(offset[first])),
                       "axis_inertia_shift_fraction": float(parallel_axis_shift[first] / minimum_moment),
                       "principal_bending_inertias_m4": principal,
                       "equivalent_perimeter_m": equivalent_perimeter, "polar_inertia_m4": polar})
    return result


def native_line_data(native, config):
    definition = read(native / "definition.json")
    require(definition["mesh_type"] == 4, "Expected a native beam mesh.")
    xyz, rows = load_mesh(native)
    points = {node: xyz[node] for node in sorted({i for row in rows for i in row[1:3]})}
    lengths = [np.linalg.norm(points[row[2]] - points[row[1]]) for row in rows]
    require(all(v > 1e-7 for v in lengths) and len(definition["solid_geometry"]) > 0,
            "A straight-beam body or mesh segment is missing.")
    require(len({tuple(sorted(row[1:3])) for row in rows}) == len(rows), "Repeated beam segment.")
    material_items = definition["materials"]
    require(material_items and all(m["BeamType"] == m["BeamEnd1ConnectionType"] == m["BeamEnd2ConnectionType"] == 0
                                    for m in material_items), "Beam releases or members differ.")
    material = material_items[0]["material"]
    require(all(m["material"]["properties_SI"] == material["properties_SI"] for m in material_items),
            "Independent straight-beam model requires a homogeneous material.")
    properties = material["properties_SI"]
    require(material["model_type"] == 0 and not any(properties[k]["temperature_curve"] for k in ("EX", "NUXY", "DENS")),
            "Expected constant isotropic beam material.")
    young, poisson, density = (float(properties[k]["value"]) for k in ("EX", "NUXY", "DENS"))
    require(young > 0 and density > 0 and -1 < poisson < 0.5, "Invalid native beam elastic properties.")
    width = config["section_width_m"]
    wall = config.get("section_wall_m", width/2)
    require(math.isfinite(width) and math.isfinite(wall) and width > 0 and 0 < wall <= width/2,
            "Provide a positive square width and a wall thickness within half the width.")
    bore = width - 2*wall
    area = width**2 - bore**2
    inertia = (width**4 - bore**4) / 12
    torsion = .1406*width**4 if bore == 0 else (width-bore)/2*((width+bore)/2)**3
    perimeter = 4 * (width + bore)
    # Solid CAD volume checks that line connectivity and the published section describe the same bodies.
    cad_area = math.fsum(item["volume_m3"] for item in definition["solid_geometry"]) / math.fsum(lengths)
    area_tolerance = config.get("cad_area_tolerance", .025)
    require(math.isfinite(area_tolerance) and 0 < area_tolerance <= .1, "Invalid CAD area comparison tolerance.")
    require(math.isclose(area, cad_area, rel_tol=area_tolerance),
            f"Beam nominal section area {area:.9g} disagrees with CAD volume/length {cad_area:.9g}.")
    use_measured = config.get("cad_section", False)
    require(type(use_measured) is bool, "cad_section must be Boolean.")
    measured_sections = cad_section_inertias(definition["solid_geometry"], points, rows, area, cad_area, inertia,
                                            perimeter, inertia_tolerance=.18 if use_measured else .025,
                                            perimeter_tolerance=area_tolerance)
    definition["cad_section_binding"] = measured_sections
    if use_measured:
        require(len(measured_sections) == 1, "Measured section override expects one prismatic CAD body.")
        area, inertia = cad_area, measured_sections[0]["polar_inertia_m4"] * cad_area / (2*area)
    return definition, points, rows, lengths, (young, young / (2 * (1 + poisson)), density, area, inertia, torsion), cad_area


def beam_joint_at(points, coordinate):
    coordinate = np.asarray(coordinate, dtype=float)
    require(coordinate.shape == (3,) and np.isfinite(coordinate).all(), "Expected a finite 3D beam joint.")
    matches = [node for node, point in points.items() if np.linalg.norm(point - coordinate) < 1e-6]
    require(len(matches) == 1, f"Beam joint {coordinate} does not map to one physical mesh node.")
    return matches[0]


def selected_beam_joints(selection, points, name):
    joints = set()
    for item in selection:
        nodes = set(item.get("nodes") or [])
        geometry = item.get("geometry") or {}
        if geometry.get("kind") == "vertex":
            joint = beam_joint_at(points, geometry.get("xyz_m"))
            require(nodes.intersection(points) <= {joint}, f"Native vertex and node evidence differ for {name}.")
            joints.add(joint)
        else:
            require(nodes and nodes <= points.keys(), f"Incomplete native beam joint evidence for {name}.")
            joints.update(nodes)
    return joints


def endpoint_joints(points, rows, valence, condition):
    selector = condition["at"]
    require(selector in ("start", "end", "ends"), "Unknown beam support selector.")
    tips = [node for node, count in valence.items() if count == 1]
    require(len(tips) == 2 and len(rows) == len(points) - 1,
            "Endpoint selection requires a single straight, unbranched beam.")
    origin = points[tips[0]]
    span = points[tips[1]] - origin
    length = np.linalg.norm(span)
    require(length > 0, "The beam endpoints must be distinct.")
    axis = span / length
    if "axis_direction" not in condition:
        # Keep the original positive-global-axis convention for legacy cards.
        sense = axis[np.argmax(np.abs(axis))]
    else:
        direction = np.asarray(condition["axis_direction"], dtype=float)
        require(direction.shape == (3,) and np.isfinite(direction).all()
                and math.isclose(np.linalg.norm(direction), 1, rel_tol=0, abs_tol=1e-7),
                "axis_direction must be a unit vector in model coordinates.")
        sense = axis @ direction
        require(np.linalg.norm(np.cross(axis, direction)) <= 1e-7,
                "axis_direction does not follow the measured beam centerline.")
    axis *= math.copysign(1, sense)
    offsets = np.array(list(points.values())) - origin
    projected = offsets @ axis
    order = np.argsort(projected)
    ordered = np.asarray(list(points))[order]
    actual = {frozenset(row[1:3]) for row in rows}
    expected = {frozenset((start, end)) for start, end in zip(ordered[:-1], ordered[1:])}
    require(np.max(np.linalg.norm(offsets - np.outer(projected, axis), axis=1)) <= 1e-7
            and np.all(np.diff(projected[order]) > 0) and actual == expected,
            "Endpoint selection requires a single straight, unbranched beam.")
    return {int(ordered[0]), int(ordered[-1])} if selector == "ends" else {
        int(ordered[0] if selector == "start" else ordered[-1])}


def beam_restraints(definition, points, rows, config):
    active = [b for b in definition["boundaries"] if b["State"] == 0]
    require(all(b["Type"] == 2 and b["parameters"]["kind"] == "restraint" for b in active),
            "Saved beam study contains non-restraint loads.")
    expected = config["supports"]
    require({b["Name"] for b in active} == set(expected), "Saved beam restraint names differ from the approved card.")
    degrees, oblique = {}, {}
    valence = dict.fromkeys(points, 0)
    for row in rows:
        for n in row[1:3]:
            valence[n] += 1
    for b in active:
        p = b["parameters"]
        condition = expected[b["Name"]]
        require(p["restraint_type"] == condition["kind"] and
                all(abs(n) < 1e-12 for n in p["translation"] + p["rotation"]),
                "Saved beam support type or value differs.")
        expected_valence = condition.get("joint_valence")
        requested = condition.get("points_m")
        if expected_valence is not None:
            require(type(expected_valence) is int and expected_valence >= 1 and requested is not None,
                    "An explicit positive joint_valence requires approved points_m.")
        if requested is None:
            selector = condition["at"]
            if selector == "square_xy_corners":
                # Historical cards retain their published selection rule.
                require("axis_direction" not in condition, "axis_direction applies to a beam endpoint selector.")
                coordinates = np.array(list(points.values()))
                low, high = coordinates.min(axis=0), coordinates.max(axis=0)
                require(high[2] - low[2] < 1e-7 and math.isclose(high[0]-low[0], high[1]-low[1], rel_tol=1e-5),
                        "Legacy square_xy_corners selector requires a square in global XY.")
                requested = [[x,y,low[2]] for x in (low[0],high[0]) for y in (low[1],high[1])]
                target = {beam_joint_at(points, coordinate) for coordinate in requested}
            else:
                target = endpoint_joints(points, rows, valence, condition)
        else:
            require("axis_direction" not in condition, "axis_direction applies to a beam endpoint selector.")
            target = {beam_joint_at(points, coordinate) for coordinate in requested}
        require(target, "The approved beam support has no joints.")
        if b["selected"]:
            assigned = selected_beam_joints(b["selected"], points, b["Name"])
            require(assigned == target,
                    f"Saved beam support {b['Name']} does not match the input joints. "
                    f"Missing nodes: {sorted(target - assigned)}. Extra nodes: {sorted(assigned - target)}.")
        dofs = condition["dofs"]
        directions = []
        if condition["kind"] == "swsRestraintTypeReferenceGeometry":
            flags = [i for i, on in enumerate(p["translation_enabled"] + p["rotation_enabled"]) if on]
            require(p["coordinate_type"] == 1 and flags == dofs,
                    "Saved joint support component flags differ.")
            basis = reference_basis(b.get("reference") or {}, 1, None, None)
            if config.get("mode_family") == "xy":
                require(np.allclose(np.abs(basis), np.eye(3), rtol=0, atol=1e-9),
                        "XY modal transfer requires fixture axes aligned with global axes.")
            dofs = []
            for local in flags:
                axis = basis[local % 3]
                offset = 3 * (local // 3)
                if np.linalg.norm(np.delete(axis, np.argmax(np.abs(axis)))) < 1e-7:
                    dofs.append(offset + axis_of(axis) - 1)
                else:
                    row = np.zeros(6)
                    row[offset:offset+3] = axis
                    directions.append(row)
        elif config.get("mode_family") == "xy":
            require((condition["kind"], tuple(condition["dofs"])) in (
                ("swsRestraintTypeFixed", tuple(range(6))), ("swsRestraintTypeImmovable", (0, 1, 2))),
                "Unsupported fixture for XY modal transfer.")
        for i in target:
            if expected_valence is None:
                require(valence[i] <= 2, "A multi-member support requires explicit points_m and joint_valence.")
            else:
                require(valence[i] == expected_valence,
                        f"Beam joint at node {i} has {valence[i]} incident elements, expected {expected_valence}.")
            degrees.setdefault(i, set()).update(dofs)
            if directions:
                oblique.setdefault(i, []).extend(directions)
    return degrees, oblique


def fixed_degrees(definition, points, rows, config):
    degrees, oblique = beam_restraints(definition, points, rows, config)
    require(not oblique, "The requested global degrees do not represent all saved restraint directions.")
    return degrees


def beam_basis(tangent):
    helper = np.eye(3)[np.argmin(np.abs(tangent))]
    normal = np.cross(tangent, helper)
    normal /= np.linalg.norm(normal)
    return np.stack([tangent, np.cross(normal, tangent), normal])


def assemble(points, rows, constants, *, element_matrices=beam_matrices):
    numbers = {key: index for index, key in enumerate(points)}
    indices, columns, stiffness, mass = [], [], [], []
    for row in rows:
        a, b = row[1:3]
        direction = points[b] - points[a]
        length = np.linalg.norm(direction)
        basis = beam_basis(direction / length)
        transform = np.kron(np.eye(4), basis)
        k, m = element_matrices(length, *constants)
        degrees = [numbers[i]*6+j for i in (a,b) for j in range(6)]
        indices.extend(np.repeat(degrees, 12))
        columns.extend(np.tile(degrees, 12))
        stiffness.extend((transform.T @ k @ transform).ravel())
        mass.extend((transform.T @ m @ transform).ravel())
    shape = (6*len(points),) * 2
    return (sparse.coo_matrix((entries, (indices, columns)), shape=shape).tocsc()
            for entries in (stiffness, mass))


def matrix_inf_norm(matrix):
    return float(np.max(np.asarray(abs(matrix).sum(axis=1)), initial=0))


def xy_eigenpairs(stiffness, mass, dofs, count, shift):
    """Merge the reflection-even and reflection-odd spectra without mixing coincident roots."""
    xy = np.flatnonzero(np.isin(dofs, XY_DOFS))
    normal = np.flatnonzero(np.isin(dofs, NORMAL_DOFS))
    coupling = {}
    for matrix, label in ((stiffness, "stiffness"), (mass, "mass")):
        ratio = matrix_inf_norm(matrix[xy, :][:, normal]) / matrix_inf_norm(matrix)
        require(ratio < 1e-10, f"XY and normal beam DOFs are coupled in {label}.")
        coupling[label] = ratio

    values, vectors, families = [], [], []
    for indices, family in ((xy, "xy"), (normal, "normal")):
        if not indices.size:
            continue
        size = min(count, len(indices))
        k, m = stiffness[indices, :][:, indices], mass[indices, :][:, indices]
        if size == len(indices):
            roots, block_vectors = eigh(k.toarray(), m.toarray())
        else:
            roots, block_vectors = eigsh(k, k=size, M=m, sigma=shift, which="LM", tol=1e-10,
                                         v0=np.random.default_rng(2026).normal(size=len(indices)))
        expanded = np.zeros((len(dofs), size))
        expanded[indices] = block_vectors
        values.extend(roots)
        vectors.append(expanded)
        families.extend([family] * size)
    order = np.argsort(values, kind="stable")[:count]
    return np.asarray(values)[order], np.concatenate(vectors, axis=1)[:, order], [families[i] for i in order], coupling


def xy_shape_stations(stations):
    stations = np.asarray(stations, dtype=float)
    require(stations.ndim == 2 and stations.shape[1] == 3 and len(stations) > 0 and np.isfinite(stations).all(),
            "shape_points_m must be a nonempty list of finite 3D coordinates.")
    return stations


def sample_xy_shapes(points, rows, stations, modes):
    """Evaluate global UX and UY at the same approved locations on any line mesh."""
    stations = xy_shape_stations(stations)
    coordinates = np.array(list(points.values()))
    index = {node: i for i, node in enumerate(points)}
    start, end = np.array([(index[row[1]], index[row[2]]) for row in rows]).T
    axes = coordinates[end] - coordinates[start]
    lengths = np.linalg.norm(axes, axis=1)
    directions = axes / lengths[:, None]
    samples = []
    for station in stations:
        coincident = np.flatnonzero(np.linalg.norm(coordinates - station, axis=1) < 1e-7)
        if coincident.size:
            require(len(coincident) == 1, "XY shape station matches disconnected coincident beam nodes.")
            samples.append(modes[coincident[0], :2, :])
            continue
        along = np.einsum("ij,ij->i", station-coordinates[start], directions)
        projected = coordinates[start] + along[:, None] * directions
        edge = np.flatnonzero((along > 0) & (along < lengths) &
                              (np.linalg.norm(projected - station, axis=1) < 1e-7))
        require(len(edge) == 1, f"XY shape station {station} does not select one beam span.")
        i = edge[0]
        tangent = directions[i, :2]
        normal = np.array([-tangent[1], tangent[0]])
        a, b = modes[start[i]], modes[end[i]]
        t = along[i] / lengths[i]
        axial = tangent @ ((1-t)*a[:2] + t*b[:2])
        transverse = ((1-3*t**2+2*t**3)*(normal @ a[:2]) + (3*t**2-2*t**3)*(normal @ b[:2]) +
                      lengths[i]*((t-2*t**2+t**3)*a[5] + (-t**2+t**3)*b[5]))
        samples.append(tangent[:, None]*axial + normal[:, None]*transverse)
    return np.asarray(samples)


def xy_subspace_alignment(left, right, orders):
    """Compare the spans of sampled XY displacements, independent of eigensolver basis."""
    require(left["points_m"] == right["points_m"], "XY subspace stations differ.")
    require(orders and len(set(orders)) == len(orders), "XY modal group must contain distinct ordered modes.")
    bases = []
    for archive in (left, right):
        require(all(str(order) in archive["translations"] for order in orders), "Missing XY shape in the modal group.")
        columns = [np.asarray(archive["translations"][str(order)], dtype=float) for order in orders]
        require(all(column.shape == (len(archive["points_m"]), 2) and np.isfinite(column).all()
                    for column in columns), "Invalid sampled XY displacement.")
        matrix = np.column_stack([column.ravel() for column in columns])
        basis, singular, _ = np.linalg.svd(matrix, full_matrices=False)
        require(len(singular) == len(orders) and singular[-1] > singular[0]*1e-12,
                "Sampled XY displacement does not span the modal group.")
        bases.append(basis)
    cosines = np.clip(svdvals(bases[0].T @ bases[1]), 0.0, 1.0)
    return {"mac": (cosines**2).tolist(), "principal_angles_deg": np.degrees(np.arccos(cosines)).tolist()}


def solve_beam(native, output, config):
    definition, points, rows, lengths, constants, cad_area = native_line_data(native, config)
    degrees, oblique = beam_restraints(definition, points, rows, config)
    stiffness, mass = assemble(points, rows, constants)
    dimensions = np.ptp(np.array(list(points.values())), axis=0)
    scale = max(dimensions)
    constrained = np.array([i*6+j for i,n in enumerate(points) for j in degrees.get(n, [])], dtype=int)
    fixed_translation = constrained[constrained % 6 < 3]
    free = np.setdiff1d(np.arange(6*len(points)), constrained)
    units = np.tile([1, 1, 1, 1/scale, 1/scale, 1/scale], len(points))
    projection = None
    if oblique:
        blocks = []
        restraint_rows = []
        identity = np.eye(6)
        for node in points:
            fixed = sorted(degrees.get(node, ()))
            directions = oblique.get(node)
            if directions:
                rows_at_joint = np.vstack((identity[fixed], directions))
                blocks.append(null_space(rows_at_joint, rcond=1e-10))
                restraint_rows.append(rows_at_joint)
            else:
                blocks.append(identity[:, np.setdiff1d(np.arange(6), fixed)])
                restraint_rows.append(identity[fixed])
        projection = sparse.diags(units) @ sparse.block_diag(blocks, format="csc")
        k = (projection.T @ stiffness @ projection).tocsc()
        m = (projection.T @ mass @ projection).tocsc()
    else:
        transform = sparse.diags(units[free])
        k = transform @ stiffness[free,:][:,free] @ transform
        m = transform @ mass[free,:][:,free] @ transform
    young, shear, density, area, inertia, torsion = constants
    ratio = young*inertia/(density*area*scale**4)
    requested = config["mode_count"]
    mode_family = config.get("mode_family")
    xy = mode_family == "xy"
    computed = min(k.shape[0] if xy else k.shape[0]-2, requested + max(8, requested))
    require(0 < requested <= computed, "Insufficient beam degrees of freedom.")
    bending_axis = None
    if mode_family == "bending":
        axes = np.array([section["neutral_axis"] for section in definition["cad_section_binding"]])
        bending_axis = axes[0]
        require(np.allclose(abs(axes @ bending_axis), 1, atol=1e-8, rtol=0),
                "Bending-only mode selection requires a shared longitudinal direction. Select the full spectrum for a frame.")
    if xy:
        require(dimensions[2] < 1e-7 and np.count_nonzero(np.isin(free % 6, XY_DOFS)) > 0,
                "XY modal transfer requires an XY centerline plane with in-plane DOFs.")
        values, vectors, families, coupling = xy_eigenpairs(k, m, free % 6, computed, -ratio*.01)
    else:
        values, vectors = eigsh(k, k=computed, M=m, sigma=-ratio*.01, which="LM", tol=1e-10,
                                v0=np.random.default_rng(2026).normal(size=k.shape[0]))
    k_norm, m_norm = matrix_inf_norm(k), matrix_inf_norm(m)
    modes, selected = [], []
    xy_vectors, xy_orders = [], []
    xy_order = 0
    cutoff = ratio * 1e-4
    require(np.min(values) >= -cutoff, "Beam model has a negative elastic eigenvalue.")
    rigid = int(np.sum(np.abs(values) <= cutoff))
    if "rigid_modes" in config:
        require(rigid == config["rigid_modes"], f"Expected {config['rigid_modes']} rigid modes, found {rigid}.")
    for i, value in enumerate(values):
        q = vectors[:,i]
        q_peak = float(np.max(np.abs(q)))
        residual = float(np.max(np.abs(k @ q - value*(m @ q)))/(q_peak*(k_norm+abs(value)*m_norm)))
        if projection is None:
            full = np.zeros(6*len(points))
            full[free] = units[free]*q
        else:
            full = projection @ q
        joint_dofs = full.reshape(-1, 6)
        translations = joint_dofs[:, :3]
        squares = np.sum(translations**2, axis=0)
        components = squares/squares.sum() if squares.sum() > 1e-24 else np.zeros(3)
        peak_shape = float(np.linalg.norm(translations, axis=1).max())
        if bending_axis is not None:
            axial_motion = translations @ bending_axis
            if value <= cutoff or peak_shape < 1e-7 or axial_motion @ axial_motion > .01 * squares.sum():
                continue
        peak_node = list(points)[int(np.argmax(np.linalg.norm(translations, axis=1)))]
        entry = {"mode":len(modes)+1,"native_order_independent":i+1,"eigenvalue_rad2_s2":float(value),
                 "angular_rad_s":math.sqrt(max(0.0,value)),"hz":math.sqrt(max(0.0,value))/(2*math.pi)}
        if xy:
            if families[i] == "xy":
                xy_order += 1
                if "shape_points_m" in config:
                    xy_vectors.append(full)
                    xy_orders.append(i+1)
            entry.update(family=families[i], xy_order=xy_order if families[i] == "xy" else None)
        modes.append(entry)
        require(residual < 1e-8, "Independent beam modal backward error exceeds the gate.")
        restraint = float(np.max(np.abs(full[fixed_translation]), initial=0.0)/max(peak_shape,1e-30))
        if projection is not None:
            translation_error = 0.
            rotation_error = 0.
            for constraints, joint in zip(restraint_rows, joint_dofs):
                translation_error = max(translation_error, np.max(np.abs(constraints[:, :3] @ joint[:3]), initial=0.))
                rotation_error = max(rotation_error, np.max(np.abs(constraints[:, 3:] @ joint[3:]), initial=0.))
            restraint = float(translation_error / max(peak_shape,1e-30))
            peak_rotation = np.max(np.abs(joint_dofs[:, 3:]))
            require(rotation_error <= 1e-8 * max(peak_rotation, 1e-30),
                    "Independent beam mode violates a saved rotational restraint.")
        selected.append({"components":components.tolist(),"translation_constraint_residual":restraint,
                         "matrix_backward_error":residual,"peak_native_node":peak_node,
                         "max_translation_amplitude":peak_shape})
        if len(modes) == requested:
            break
    require(len(modes) == requested, "Not enough compatible beam eigenmodes.")
    output.mkdir(parents=True, exist_ok=True)
    spectrum = {"modes":modes,"signatures":dict(enumerate(selected,1)),"rigid_modes":rigid,
                                  "python":platform.python_version(),"numpy":np.__version__,"scipy":scipy.__version__,
                                  "section_area_m2":area,"cad_equivalent_area_m2":cad_area,
                                  "cad_section_binding":definition["cad_section_binding"],
                                  "section_inertia_m4":inertia,"torsion_m4":torsion,"young_Pa":young,
                                  "shear_Pa":shear,"density_kg_m3":density,"line_length_m":math.fsum(lengths),
                                  "node_count":len(points),"element_count":len(rows),
                                  "matrix_nnz":k.nnz,"constraints":{str(n):sorted(d) for n,d in degrees.items()}}
    if oblique:
        spectrum["oblique_constraints_global"] = {
            str(node): np.array(directions).tolist() for node, directions in oblique.items()
        }
    if xy:
        spectrum["xy_partition"] = {"dofs": list(XY_DOFS), "normal_dofs": list(NORMAL_DOFS),
                                    "off_block_relative": coupling}
        if "shape_points_m" in config:
            require(xy_vectors, "No XY eigenmodes to sample in the requested full spectrum.")
            fields = np.column_stack(xy_vectors).reshape(len(points), 6, -1)
            sampled = sample_xy_shapes(points, rows, config["shape_points_m"], fields)
            write(output/"xy-shapes.json", {"points_m": config["shape_points_m"],
                                           "translations": {str(order): sampled[:, :, j].tolist()
                                                            for j, order in enumerate(xy_orders)}})
    write(output/"spectrum.json", spectrum)
    return modes, dict(enumerate(selected,1))
