"""Audit a single-step CalculiX tetrahedral deck and its saved nodal evidence."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from hashlib import file_digest
from itertools import combinations
import json
from math import dist, fsum, hypot, isclose, isfinite, ulp
from pathlib import Path
from statistics import median
from struct import pack, unpack


LENGTH_TO_MM = {"mm": 1.0, "m": 1000.0, "in": 25.4}
FORCE_TO_N = {"N": 1.0, "kN": 1000.0, "lbf": 4.4482216152605}
TET_NODES = {"C3D4": 4, "C3D10": 10}
FRD_TET_TYPES = {"C3D4": "3", "C3D10": "6"}
C3D10_FACES = ((0, 2, 1, 6, 5, 4), (0, 1, 3, 4, 8, 7),
               (0, 3, 2, 7, 9, 6), (1, 2, 3, 5, 9, 8))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def number(text):
    value = float(text.upper().replace("D", "E"))
    require(isfinite(value), f"Nonfinite deck or result value: {text}")
    return value


def format_ccx_real(value, precision=14):
    """Format a real for an inline CalculiX card's 20-character field."""
    value = float(value)
    require(isfinite(value), f"Nonfinite CalculiX input: {value}")
    text = format(value, f".{precision}g")
    if len(text) > 20:
        # Thirteen significant digits leave room for a sign and a three-digit exponent.
        text = format(value, ".13g")
    return text


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def cells(line):
    return [part.strip() for part in line.rstrip(",").split(",")]


def keyword_blocks(lines):
    header = None
    rows = []
    for line in lines:
        line = line.strip()
        if line.startswith("*") and not line.startswith("**"):
            if header:
                yield *header, rows
            name, *options = cells(line[1:])
            header = name.upper(), {key.strip().upper(): value.strip().upper()
                                    for key, _, value in (option.partition("=") for option in options)}
            rows = []
        elif header and line:
            rows.append(line)
    if header:
        yield *header, rows


@dataclass
class StaticDeck:
    nodes: dict
    elements: dict
    fixed_dofs: dict
    loads: dict
    load_groups: dict
    young: float
    poisson: float
    step_end: float | None = None


def read_deck(path, *, check_equilibrium=False):
    """Read explicit, global translational loads and homogeneous Dirichlet supports."""
    with path.open(encoding="utf-8-sig") as stream:
        blocks = list(keyword_blocks(stream))
    steps = [options for name, options, _ in blocks if name == "STEP"]
    require(len(steps) == 1 and steps[0].get("NLGEOM", "NO") == "NO"
            and sum(name == "STATIC" for name, _, _ in blocks) == 1,
            "Expected a single small-displacement static step")
    allowed = {"HEADING", "NODE", "ELEMENT", "ELSET", "NSET", "PHYSICAL CONSTANTS", "DENSITY",
               "MATERIAL", "ELASTIC", "EXPANSION", "SOLID SECTION", "STEP", "STATIC", "BOUNDARY",
               "CLOAD", "NODE FILE", "EL FILE", "NODE PRINT", "EL PRINT", "OUTPUT", "END STEP"}
    unknown = sorted({name for name, _, _ in blocks} - allowed)
    require(not unknown, f"Unsupported keywords for the load audit: {', '.join(unknown)}")
    step_end = None
    if check_equilibrium:
        static_options, static_rows = next((opts, rows) for name, opts, rows in blocks if name == "STATIC")
        static_data = [cells(line) for line in static_rows if not line.startswith("**")]
        require(set(steps[0]) <= {"NLGEOM", "INC"} and set(static_options) <= {"DIRECT", "SOLVER"}
                and len(static_data) <= 1 and all(len(row) <= 4 for row in static_data),
                "Expected an ordinary small-displacement static step for equilibrium")
        period = static_data[0][1:2] if static_data else []
        step_end = number(period[0]) if period and period[0] else 1.0
        require(step_end > 0, "Static step period must be positive")

    nodes, elements, sets = {}, {}, {}
    boundaries, elastic = [], []
    loads, groups = {}, {}
    for name, options, rows in blocks:
        data = [cells(line) for line in rows if not line.startswith("**")]
        if name == "NODE":
            require(set(options) <= {"NSET", "SYSTEM"} and options.get("SYSTEM", "R") == "R",
                    "Expected inline Cartesian nodes")
            for node, x, y, z in data:
                identifier = int(node)
                require(identifier > 0 and identifier not in nodes, f"Invalid or duplicate node {node}")
                nodes[identifier] = tuple(map(number, (x, y, z)))
                if "NSET" in options:
                    sets.setdefault(options["NSET"], set()).add(identifier)
        elif name == "ELEMENT":
            kind = options.get("TYPE")
            require(set(options) <= {"TYPE", "ELSET"}, "Expected inline element connectivity")
            require(kind in TET_NODES, f"Unsupported tetrahedral element type: {kind}")
            for element, *connection in data:
                identifier = int(element)
                connection = tuple(map(int, connection))
                require(identifier > 0 and identifier not in elements
                        and len(connection) == len(set(connection)) == TET_NODES[kind],
                        f"Invalid or incomplete {kind} connectivity at element {element}")
                elements[identifier] = kind, connection
        elif name == "NSET":
            require("NSET" in options and set(options) <= {"NSET", "GENERATE"}, "Expected inline node sets")
            members = sets.setdefault(options["NSET"], set())
            for row in data:
                ids = tuple(map(int, row))
                if "GENERATE" in options:
                    first, last, stride = ids
                    require(0 < first <= last and stride > 0 and (last-first) % stride == 0,
                            f"Invalid generated node set: {options['NSET']}")
                    members.update(range(first, last+1, stride))
                else:
                    members.update(ids)
        elif name == "BOUNDARY":
            require(not options, "Boundary options require separate interpretation")
            boundaries.extend(data)
        elif name == "CLOAD":
            require(not options, "Load options require separate interpretation")
            group = "CLOAD"
            for line in rows:
                if line.startswith("**"):
                    head, _, label = line[2:].strip().partition(":")
                    if head.lower() == "node loads on shape" and label.strip():
                        group = label.strip()
                    continue
                node, dof, value = cells(line)
                key = int(node), int(dof)
                require(key[1] in (1, 2, 3), f"Expected a global translational load at node/DOF {key}")
                component = number(value)
                # CalculiX adds contributions to the same node and direction within a step.
                loads[key] = fsum((loads.get(key, 0.0), component))
                group_loads = groups.setdefault(group, {})
                group_loads[key] = fsum((group_loads.get(key, 0.0), component))
        elif name == "ELASTIC":
            require(options.get("TYPE", "ISOTROPIC") == "ISOTROPIC",
                    "Expected an isotropic linear elastic material")
            elastic.extend(data)

    require(nodes and elements and all(n in nodes for _, conn in elements.values() for n in conn),
            "Incomplete tetrahedral mesh")
    require(len(elastic) == 1 and len(elastic[0]) == 2, "Expected one elastic modulus and Poisson ratio")
    young, poisson = map(number, elastic[0])
    require(young > 0 and -1 < poisson < 0.5, "Invalid isotropic elastic constants")
    fixed = {}
    for target, first, *rest in boundaries:
        require(len(rest) <= 2, "Invalid translational boundary entry")
        last = rest[0] if rest and rest[0] else first
        require(not (len(rest) == 2 and rest[1]) or number(rest[1]) == 0, "Expected zero displacement restraints")
        lo, hi = int(first), int(last)
        require(1 <= lo <= hi <= 3, "Expected restrained translational degrees of freedom")
        members = {int(target)} if target.isdecimal() else sets.get(target.upper())
        require(members and members <= nodes.keys(), f"Missing boundary nodes: {target}")
        for node in members:
            fixed.setdefault(node, set()).update(range(lo, hi + 1))
    require(fixed and loads and all(node in nodes for node, _ in loads), "Missing support or load nodes")
    return StaticDeck(nodes, elements, fixed, loads, groups, young, poisson, step_end)


def frd_vectors(stream, width=3):
    vectors = {}
    labels = []
    for line in stream:
        if line.startswith(" -3"):
            require(vectors, "Empty FRD vector block")
            return vectors, labels
        if line.startswith(" -5"):
            labels.append(line.split()[1])
            continue
        require(line.startswith(" -1") and len(line.rstrip()) >= 13 + 12*width,
                "Expected long-format ASCII FRD nodal values")
        node = int(line[3:13])
        require(node > 0 and node not in vectors, f"Invalid or duplicate FRD node {node}")
        vectors[node] = tuple(line[i:i+12].strip() for i in range(13, 13 + 12*width, 12))
    raise ValueError("Truncated FRD vector block")


def check_coordinates(coordinates, expected):
    require(coordinates.keys() == expected.keys(), "FRD geometry node IDs differ from the deck")
    for node, point in coordinates.items():
        for text, exact in zip(point, expected[node], strict=True):
            printed = number(text)
            resolution = 10.0 ** Decimal(text.upper().replace("D", "E")).as_tuple().exponent
            if abs(printed-exact) <= 0.5 * resolution + 4 * ulp(exact):
                continue
            # CalculiX can cast coordinates to float32 before formatting them.
            single = unpack("f", pack("f", exact))[0]
            require(isfinite(single) and abs(printed-single) <= 0.5 * resolution + 4 * ulp(single),
                    f"FRD coordinates differ from the deck for node {node}")


def read_displacement(path, expected_nodes=None):
    """Read one long-format ASCII DISP block, optionally matching the FRD coordinates to the deck."""
    field = None
    coordinates_checked = False
    with path.open(encoding="ascii") as stream:
        for line in stream:
            if expected_nodes is not None and line.startswith("    2C"):
                require(not coordinates_checked, "Expected one FRD geometry block")
                coordinates, _ = frd_vectors(stream)
                check_coordinates(coordinates, expected_nodes)
                coordinates_checked = True
            elif line.startswith(" -4") and line.split()[1:2] == ["DISP"]:
                require(field is None, "Expected a single saved DISP field")
                entries, labels = frd_vectors(stream)
                require(labels[:3] == ["D1", "D2", "D3"], "Expected nodal XYZ displacement components")
                field = {node: tuple(map(number, row)) for node, row in entries.items()}
    require(field, "No complete nodal XYZ displacement field")
    require(expected_nodes is None or coordinates_checked, "Missing FRD geometry")
    return field


def check_frd_connectivity(path, elements):
    """Bind the long ASCII element block to the executed tetrahedron IDs and connectivity."""
    checked = set()
    with path.open(encoding="ascii") as stream:
        for line in stream:
            if not line.startswith("    3C"):
                continue
            for header in stream:
                if header.startswith(" -3"):
                    require(checked == elements.keys(), "Missing FRD element records")
                    return
                fields = header.split()
                require(len(fields) == 5 and fields[0] == "-1", "Expected a long ASCII FRD element header")
                identifier = int(fields[1])
                require(identifier in elements and identifier not in checked, f"Invalid FRD element {identifier}")
                kind, expected = elements[identifier]
                entry = next(stream, "")
                end = 3 + 10 * len(expected)
                require(fields[2] == FRD_TET_TYPES[kind] and entry.startswith(" -2") and len(entry.rstrip()) == end,
                        f"Expected a long ASCII FRD {kind} connectivity record")
                # Adjacent node IDs can fill all ten characters of their fields.
                connectivity = tuple(int(entry[i:i+10]) for i in range(3, end, 10))
                require(expected == connectivity, f"FRD element {identifier} differs from the executed deck")
                checked.add(identifier)
    raise ValueError("Missing or truncated FRD element block")


def frd_timed_vectors(path, expected_nodes, requested):
    """Yield each requested long ASCII field with its verified geometry and time."""
    labels_by_field = {
        "DISP": ["D1", "D2", "D3"], "FORC": ["F1", "F2", "F3"],
        "NDTEMP": ["T"], "STRESS": ["SXX", "SYY", "SZZ", "SXY", "SYZ", "SZX"],
    }
    require(set(requested) <= labels_by_field.keys(), "Unsupported timed FRD field")
    coords_checked = False
    identity = time = None
    with path.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("    2C"):
                require(not coords_checked, "Expected one FRD reference geometry block")
                coordinates, _ = frd_vectors(stream)
                check_coordinates(coordinates, expected_nodes)
                coords_checked = True
            elif line.startswith("    1PSTEP"):
                fields = line.split()
                require(len(fields) == 4, "Expected an FRD step and increment identifier")
                _, _, increment, step = fields
                identity = int(step), int(increment)
                time = None
            elif line.startswith("  100CL"):
                # At full width the fixed-column case and time fields touch.
                if line[7:12].strip().isdecimal() and line[24:36].strip().isdecimal():
                    time = number(line[12:24])
                else:
                    fields = line.split()
                    require(len(fields) >= 3, "Missing FRD time")
                    time = number(fields[2])
            elif line.startswith(" -4"):
                heading = line.split()
                require(len(heading) >= 2, "Missing FRD field name")
                field = heading[1]
                if field in requested:
                    require(coords_checked and identity is not None and time is not None,
                            "FRD nodal field has no verified geometry, step or time")
                    expected = labels_by_field[field]
                    values, labels = frd_vectors(stream, len(expected))
                    require(labels[:len(expected)] == expected and values.keys() == expected_nodes.keys(),
                            f"FRD {field} does not cover the original XYZ mesh")
                    yield identity, time, field, {node: tuple(map(number, vector)) for node, vector in values.items()}


def read_static_end_fields(path, deck):
    """Read one DISP/FORC pair from the completed static step on the executed mesh."""
    check_frd_connectivity(path, deck.elements)
    fields = {}
    for (step, increment), time, field, values in frd_timed_vectors(path, deck.nodes, {"DISP", "FORC"}):
        require(step == 1 and increment > 0, "Expected a saved result in static step 1")
        if isclose(time, deck.step_end, rel_tol=6e-6):
            require(field not in fields, f"Expected one {field} field at the end of the static step")
            fields[field] = (increment, time, values)
    require(fields.keys() == {"DISP", "FORC"} and fields["DISP"][:2] == fields["FORC"][:2],
            "Expected DISP and FORC at the same final static increment and time")
    increment, time, displacement = fields["DISP"]
    return increment, time, displacement, fields["FORC"][2]


def resultant(nodes, entries, origin=(0.0, 0.0, 0.0)):
    """Compute the force and moment about origin in consistent model units."""
    def terms(axis):
        i, j = (axis + 1) % 3, (axis + 2) % 3
        for (node, dof), value in entries.items():
            if dof == j + 1:
                yield (nodes[node][i] - origin[i]) * value
            elif dof == i + 1:
                yield -(nodes[node][j] - origin[j]) * value
    return ([fsum(v for (_, dof), v in entries.items() if dof == d) for d in (1, 2, 3)],
            [fsum(terms(axis)) for axis in range(3)])


def audit_equilibrium(deck, forces, length_unit, force_unit, force_tol_n, moment_tol_nm):
    """Compute support reaction by subtracting applied loads from CalculiX FORC."""
    require(all(isfinite(value) and value >= 0 for value in (force_tol_n, moment_tol_nm)),
            "Expected finite, nonnegative force and moment tolerances")
    require(forces.keys() == deck.nodes.keys(), "FORC must cover the executed mesh")
    require(any(value != 0 for value in deck.loads.values()), "Equilibrium audit needs a nonzero nodal load")
    mesh_nodes = {node for _, connection in deck.elements.values() for node in connection}
    require(deck.fixed_dofs.keys() <= mesh_nodes and all(node in mesh_nodes for node, _ in deck.loads),
            "Support or load node is outside the solid mesh")

    length = LENGTH_TO_MM[length_unit] / 1000
    force = FORCE_TO_N[force_unit]
    points_m = {node: tuple(value * length for value in xyz) for node, xyz in deck.nodes.items()}
    applied_n = {key: value * force for key, value in deck.loads.items()}
    reactions_n = {}
    free_residuals = []
    for node, vector in forces.items():
        fixed = deck.fixed_dofs.get(node, ())
        free = []
        for dof, value in enumerate(vector, 1):
            key = node, dof
            residual = value * force - applied_n.get(key, 0.0)
            if dof in fixed:
                reactions_n[key] = residual
            else:
                free.append(residual)
        free_residuals.append(hypot(*free))

    applied, applied_moment = resultant(points_m, applied_n)
    support, support_moment = resultant(points_m, reactions_n)
    force_residual = [a + r for a, r in zip(applied, support, strict=True)]
    moment_residual = [a + r for a, r in zip(applied_moment, support_moment, strict=True)]
    force_error, moment_error = hypot(*force_residual), hypot(*moment_residual)
    free_error = max(free_residuals)
    return {
        "method": "frd_forc_minus_cload_at_restrained_dofs",
        "support_nodes": len(deck.fixed_dofs), "support_dofs": len(reactions_n),
        "applied_force_N": applied, "support_force_N": support, "force_residual_N": force_residual,
        "applied_moment_about_model_origin_Nm": applied_moment,
        "support_moment_about_model_origin_Nm": support_moment,
        "moment_residual_about_model_origin_Nm": moment_residual,
        "force_residual_norm_N": force_error, "moment_residual_norm_Nm": moment_error,
        "max_free_nodal_force_residual_N": free_error,
        "force_tolerance_N": force_tol_n, "moment_tolerance_Nm": moment_tol_nm,
        "passed": max(force_error, free_error) <= force_tol_n and moment_error <= moment_tol_nm,
    }


def audit(deck, field, length_unit, force_unit):
    length, force = LENGTH_TO_MM[length_unit], FORCE_TO_N[force_unit]
    def load_summary(entries):
        total, moment = resultant(deck.nodes, entries)
        return {"nodes": len({node for node, _ in entries}), "dof_entries": len(entries),
                "nonzero_dof_entries": sum(v != 0 for v in entries.values()),
                "force_N": [v * force for v in total],
                "moment_about_model_origin_Nm": [v * force * length / 1000 for v in moment]}
    axes = tuple(zip(*deck.nodes.values()))
    edges = {edge for _, conn in deck.elements.values() for edge in combinations(sorted(conn[:4]), 2)}
    lengths = [length * dist(deck.nodes[a], deck.nodes[b]) for a, b in edges]
    fixed_counts = Counter(",".join(map(str, sorted(dofs))) for dofs in deck.fixed_dofs.values())
    report = {
        "step": 1, "length_unit": length_unit, "force_unit": force_unit,
        "young_MPa": deck.young * force / length**2, "poisson": deck.poisson,
        "nodes": len(deck.nodes), "elements_by_type": dict(Counter(kind for kind, _ in deck.elements.values())),
        "corner_edge_chord_mm": {"count": len(edges), "min": min(lengths), "median": median(lengths), "max": max(lengths)},
        "bbox_mm": [length * fn(v) for fn in (min, max) for v in axes],
        "restrained_nodes_by_dof": dict(fixed_counts),
        "cload": load_summary(deck.loads), "cload_groups": {
            label: load_summary(entries) for label, entries in deck.load_groups.items()},
    }
    if field is not None:
        require(field.keys() == deck.nodes.keys(), "DISP does not cover exactly the deck's mesh nodes")
        peak = max(field, key=lambda node: hypot(*field[node]))
        report["displacement"] = {
            "whole_model_max_mm": length * hypot(*field[peak]), "node": peak,
            "xyz_mm": [length * x for x in deck.nodes[peak]],
            "vector_mm": [length * u for u in field[peak]],
            "max_restrained_component_abs_mm": length * max(
                abs(field[node][dof-1]) for node, dofs in deck.fixed_dofs.items() for dof in dofs),
        }
    return report


def c3d10_exterior_faces(deck):
    require(all(kind == "C3D10" for kind, _ in deck.elements.values()), "Traction audit requires a C3D10 mesh")
    return c3d10_boundary_facets((connection for _, connection in deck.elements.values()), deck.nodes)


TET_EDGES = ((0,1), (1,2), (2,0), (0,3), (1,3), (2,3))


def check_jacobian(connection, points):
    # Gradients of the quadratic shape functions at the four vertices. The Jacobian
    # is affine in barycentric coordinates. Sample also the six edges and centroid.
    xyz = [points[n] for n in connection]
    corners = xyz[:4]
    offsets = [[4*(m-(a+b)/2) for m,a,b in zip(mid, corners[i], corners[j])]
               for mid,(i,j) in zip(xyz[4:], TET_EDGES)]
    linear = [[x-y for x,y in zip(pt,corners[0])] for pt in corners[1:]]
    scale = max(hypot(*row) for row in linear)
    def determinant(a,b,c):
        return (a[0]*(b[1]*c[2]-b[2]*c[1]) + a[1]*(b[2]*c[0]-b[0]*c[2])
                + a[2]*(b[0]*c[1]-b[1]*c[0]))
    minimum = scale**3*1e-12
    require(determinant(*linear) > minimum, "Inverted or degenerate C3D10 corner Jacobian")
    if max(map(lambda row: hypot(*row), offsets)) <= scale*1e-14:
        return
    samples = [(i,) for i in range(4)] + list(TET_EDGES) + [tuple(range(4))]
    for sample in samples:
        deriv = [[0.0]*3 for _ in range(4)]
        for (i,j), offset in zip(TET_EDGES, offsets):
            for a,b in ((i,j),(j,i)):
                if a in sample:
                    for k in range(3):
                        deriv[b][k] += offset[k]/len(sample)
        jac = [[row[k]+deriv[j+1][k]-deriv[0][k] for k in range(3)] for j,row in enumerate(linear)]
        require(determinant(*jac) > minimum, "Nonpositive sampled C3D10 Jacobian")


def c3d10_boundary_facets(connectivity, points=None):
    incident = defaultdict(list)
    edges, owners, corners = {}, {}, set()
    for connection in connectivity:
        require(len(connection) == len(set(connection)) == 10, "Invalid C3D10 connectivity")
        corners.update(connection[:4])
        for (i,j), mid in zip(TET_EDGES, connection[4:]):
            edge = tuple(sorted((connection[i], connection[j])))
            require(edges.setdefault(edge, mid) == mid and owners.setdefault(mid, edge) == edge,
                    "Nonconforming C3D10 edge-to-midside mapping")
        if points is not None:
            check_jacobian(connection, points)
        for indices in C3D10_FACES:
            face = tuple(connection[index] for index in indices)
            incident[tuple(sorted(face[:3]))].append(face)
    require(not corners.intersection(owners), "C3D10 midside node reused as corner")
    exterior = []
    for faces in incident.values():
        if len(faces) == 1:
            exterior.append(faces[0])
        else:
            a,b,c = faces[0][:3]
            require(len(faces) == 2 and faces[1][:3] in ((a,c,b), (c,b,a), (b,a,c)),
                    "Non-manifold or equally oriented C3D10 face")
    return exterior


def trim_signature(face):
    a,b,c,ab,bc,ca = face
    return tuple(sorted((min(i,j),max(i,j),m) for i,j,m in ((a,b,ab),(b,c,bc),(c,a,ca))))


def face_facets(exterior, points, face, tolerance_mm):
    surface = face["type"]
    require(surface in {"plane", "cylinder"}, "Traction audit requires planar or cylindrical CAD regions")
    planar = surface == "plane"
    origin = face["centroid_mm"] if planar else face["axis_point_mm"]
    direction = face["outward_normal"] if planar else face["axis_direction"]
    radius = None if planar else face["radius_mm"]
    length = hypot(*direction)
    require(isfinite(length) and length > 0, "Invalid CAD face normal or axis")
    require(planar or (isfinite(radius) and radius > 0), "Invalid CAD cylinder radius")
    unit = tuple(value / length for value in direction)
    bounds = face["bbox_mm"]

    def geometry_distance(point):
        delta = tuple(x - c for x, c in zip(point, origin, strict=True))
        projection = fsum(x * n for x, n in zip(delta, unit, strict=True))
        if planar:
            residual = abs(projection)
        else:
            radial_length = hypot(*(x - projection * n for x, n in zip(delta, unit, strict=True)))
            residual = abs(radial_length - radius)
        return max(residual, *(max(lo - x, x - hi)
                               for x, lo, hi in zip(point, bounds[:3], bounds[3:], strict=True)))

    distances = {node: geometry_distance(points[node]) for node in {n for facet in exterior for n in facet}}
    facets = [facet for facet in exterior if all(distances[node] <= tolerance_mm for node in facet)]
    require(facets, f"No exterior C3D10 facets match {surface} face {face['face_index']}")

    def area_vector(a, b, c):
        u = tuple(x - y for x, y in zip(points[b], points[a], strict=True))
        v = tuple(x - y for x, y in zip(points[c], points[a], strict=True))
        return (u[1]*v[2] - u[2]*v[1], u[2]*v[0] - u[0]*v[2], u[0]*v[1] - u[1]*v[0])

    # An approved CAD-to-mesh map can separate islands and inner loops on the
    # same underlying surface. Do not infer membership from the load records.
    expected = Counter(trim_signature(item) for item in face.get("trim_facets", ()))
    subset = [item for item in facets if trim_signature(item) in expected]
    if subset:
        facets = subset
    trim_ok = bool(expected) and Counter(map(trim_signature, facets)) == expected
    normals_ok = True
    areas = []
    for a, b, c, ab, bc, ca in facets:
        corner = area_vector(a, b, c)
        triangles = (area_vector(a, ab, ca), area_vector(ab, b, bc),
                     area_vector(ca, bc, c), area_vector(ab, bc, ca))
        if planar:
            sign = fsum(x * n for x, n in zip(corner, unit, strict=True))
            normals_ok &= sign > 0
            projected = [fsum(x * n for x, n in zip(triangle, unit, strict=True)) for triangle in triangles]
            oriented = all(area * sign > 0 for area in projected)
            area = abs(fsum(projected)) / 2
        else:
            oriented = all(fsum(x * y for x, y in zip(triangle, corner, strict=True)) > 0
                           for triangle in triangles)
            area = fsum(hypot(*triangle) for triangle in triangles) / 2
        require(oriented, f"Degenerate or folded {surface} subtriangle on face {face['face_index']}")
        areas.append(area)
    corners = {node for facet in facets for node in facet[:3]}
    mids = {node for facet in facets for node in facet[3:]}
    mesh_area = fsum(areas)
    cad_area = face["area_mm2"]
    require(isfinite(cad_area) and cad_area > 0, "Invalid CAD face area")
    summary = {"face_index": face["face_index"], "exterior_facets": len(facets),
               "corner_nodes": len(corners), "midside_nodes": len(mids), "mesh_area_mm2": mesh_area,
               "cad_area_mm2": cad_area, "area_relative_difference": (mesh_area - cad_area) / cad_area,
               "max_geometric_distance_mm": max(distances[node] for node in corners | mids)}
    budget = face.get("area_relative_tolerance")
    area_ok = (type(budget) in (int, float) and isfinite(budget) and 0 <= budget < 1
               and abs(summary["area_relative_difference"]) <= budget)
    summary.update(trim_matched=trim_ok, area_matched=area_ok, normal_matched=bool(normals_ok),
                   geometry_matched=bool(trim_ok and area_ok and normals_ok), area_relative_tolerance=budget)
    return facets, areas, corners, mids, summary


def support_evidence(deck, regions):
    expected = {node for _, _, corners, mids, _ in regions for node in corners | mids}
    fixed = set(deck.fixed_dofs)
    fixed_missing, fixed_extra = expected - fixed, fixed - expected
    fixed_partial = sum(dofs != {1, 2, 3} for dofs in deck.fixed_dofs.values())
    return {"matched": not (fixed_missing or fixed_extra or fixed_partial)
            and all(r[4]["geometry_matched"] for r in regions),
            "regions": [region[4] for region in regions],
            "expected_nodes": len(expected), "restrained_nodes": len(fixed),
            "missing_nodes": len(fixed_missing), "extra_nodes": len(fixed_extra),
            "partial_dof_nodes": fixed_partial}


def traction_evidence(points, region, nodal_loads, nodal_relative_tolerance, face):
    facets, areas, corners, mids, summary = region
    # Accumulate one third of each four-subtriangle area at each edge node.
    weights = defaultdict(float)
    for facet, area in zip(facets, areas, strict=True):
        for node in facet[3:]:
            weights[node] += area / 3
    area_sum = summary["mesh_area_mm2"]
    total, moment = resultant(points, nodal_loads)
    scale = hypot(*total)
    recorded = {node for node, _ in nodal_loads}
    active = {node for (node, _), value in nodal_loads.items() if value != 0}
    load_missing, load_extra = mids - active, active - mids
    deviations = []
    for node in active | mids:
        weight = weights.get(node, 0.0) / area_sum
        deviations.append(hypot(*(nodal_loads.get((node, dof), 0.0) - value * weight
                                  for dof, value in enumerate(total, 1))))
    relative_l1 = fsum(deviations) / scale if scale else None
    matched = not (load_missing or load_extra) and relative_l1 is not None and relative_l1 <= nodal_relative_tolerance
    def paired(vector, field, tol):
        target, limit = face.get(field), face.get(tol)
        return (isinstance(target, (tuple,list)) and len(target) == 3 and
                all(type(x) in (int,float) and isfinite(x) for x in target) and
                type(limit) in (int,float) and isfinite(limit) and 0 <= limit and
                dist(vector, target) <= limit)

    force_ok = paired(total, "force_N", "force_tolerance_N")
    moment_ok = paired([x/1000 for x in moment], "moment_about_model_origin_Nm", "moment_tolerance_Nm")
    physical = matched and summary["geometry_matched"] and force_ok and moment_ok and not recorded - (corners | mids)
    return {"matched": physical, "weights_matched": matched, "force_matched": force_ok,
            "moment_matched": moment_ok, "recorded_cload_nodes": len(recorded),
            "recorded_corner_nodes": len(corners & recorded), "active_corner_nodes": len(corners & active),
            "active_nodes": len(active), "active_midside_nodes": len(mids & active),
            "missing_active_midside_nodes": len(load_missing), "extra_active_nodes": len(load_extra),
            "recorded_nodes_outside_region": len(recorded - (corners | mids)), "force_N": total,
            "moment_about_model_origin_Nm": [value / 1000 for value in moment],
            "max_nodal_force_difference_N": max(deviations),
            "nodal_force_l1_relative_difference": relative_l1}


def audit_c3d10_planar_traction(deck, fixed_faces, loaded_face, length_unit, force_unit, *,
                                geometry_tolerance_mm=0.003, nodal_relative_tolerance=1e-8):
    """Check a single planar midside CLOAD pattern by area weights and exterior connectivity."""
    require(fixed_faces and all(face["type"] == "plane" for face in [*fixed_faces, loaded_face])
            and isfinite(geometry_tolerance_mm) and geometry_tolerance_mm >= 0
            and isfinite(nodal_relative_tolerance) and nodal_relative_tolerance >= 0,
            "Expected planar fixtures and finite nonnegative pairing tolerances")
    length, force = LENGTH_TO_MM[length_unit], FORCE_TO_N[force_unit]
    points = {node: tuple(value * length for value in xyz) for node, xyz in deck.nodes.items()}
    exterior = c3d10_exterior_faces(deck)
    fixed_regions = [face_facets(exterior, points, face, geometry_tolerance_mm) for face in fixed_faces]
    support = support_evidence(deck, fixed_regions)
    region = face_facets(exterior, points, loaded_face, geometry_tolerance_mm)
    nodal_loads = {key: value * force for key, value in deck.loads.items()}
    load = traction_evidence(points, region, nodal_loads, nodal_relative_tolerance, loaded_face)
    require(hypot(*load["force_N"]) > 0, "Planar traction audit requires a nonzero resultant")
    counts = Counter(f for r in [*fixed_regions, region] for f in r[0])
    return {
        "method": "exterior_c3d10_planar_four_subtriangle_midside_weights",
        "matched": support["matched"] and load["matched"] and max(counts.values()) == 1,
        "geometry_tolerance_mm": geometry_tolerance_mm,
        "nodal_relative_tolerance": nodal_relative_tolerance,
        "supports": support,
        "load": region[4] | load,
    }


def audit_c3d10_grouped_traction(deck, fixed_faces, loaded_faces, length_unit, force_unit, *,
                                 geometry_tolerance_mm=0.003, nodal_relative_tolerance=1e-8):
    """Pair each FreeCAD midside load group to one planar or cylindrical CAD region."""
    indices = [face["face_index"] for face in [*fixed_faces, *loaded_faces]]
    require(fixed_faces and loaded_faces and len(indices) == len(set(indices))
            and isfinite(geometry_tolerance_mm) and geometry_tolerance_mm >= 0
            and isfinite(nodal_relative_tolerance) and nodal_relative_tolerance >= 0,
            "Expected distinct fixed and loaded faces with finite nonnegative pairing tolerances")
    length, force = LENGTH_TO_MM[length_unit], FORCE_TO_N[force_unit]
    points = {node: tuple(value * length for value in xyz) for node, xyz in deck.nodes.items()}
    exterior = c3d10_exterior_faces(deck)
    fixed_regions = [face_facets(exterior, points, face, geometry_tolerance_mm) for face in fixed_faces]
    loaded_regions = [face_facets(exterior, points, face, geometry_tolerance_mm) for face in loaded_faces]
    support = support_evidence(deck, fixed_regions)
    facet_counts = Counter(facet for region in [*fixed_regions, *loaded_regions] for facet in region[0])
    shared_facets = sum(count > 1 for count in facet_counts.values())
    groups = {name: {key: value * force for key, value in entries.items()}
              for name, entries in deck.load_groups.items()}
    loads = []
    selected_groups = []
    for region, face in zip(loaded_regions, loaded_faces, strict=True):
        candidates = {name: traction_evidence(points, region, entries, nodal_relative_tolerance, face)
                      for name, entries in groups.items()}
        matches = [name for name, evidence in candidates.items()
                   if evidence["matched"] and not evidence["recorded_nodes_outside_region"]]
        if len(matches) == 1:
            selected_groups.append(matches[0])
        loads.append(region[4] | {"matching_groups": matches, "groups": candidates})
    return {
        "method": "exterior_c3d10_grouped_four_subtriangle_midside_weights",
        "matched": support["matched"] and shared_facets == 0
                   and len(selected_groups) == len(loads) == len(groups) and set(selected_groups) == groups.keys(),
        "geometry_tolerance_mm": geometry_tolerance_mm,
        "nodal_relative_tolerance": nodal_relative_tolerance,
        "facets_shared_between_regions": shared_facets,
        "supports": support,
        "loads": loads,
    }


def sample_displacements(deck, field, points_mm, tolerance_mm, length_unit):
    """Read XYZ displacement only when the coordinate tolerance identifies one mesh node."""
    length = LENGTH_TO_MM[length_unit]
    locations = {node: tuple(value * length for value in xyz) for node, xyz in deck.nodes.items()}
    samples = []
    for point in points_mm:
        distances = [(dist(point, xyz), node) for node, xyz in locations.items()]
        distance, nearest = min(distances)
        count = sum(distance <= tolerance_mm for distance, _ in distances)
        sample = {
            "query_xyz_mm": list(point),
            "coordinate_tolerance_mm": tolerance_mm,
            "nearest_node": nearest,
            "nearest_xyz_mm": list(locations[nearest]),
            "distance_mm": distance,
            "nodes_in_tolerance": count,
        }
        if count == 1:
            vector_mm = [value * length for value in field[nearest]]
            sample.update(status="matched", vector_mm=vector_mm, magnitude_mm=hypot(*vector_mm))
        else:
            sample["status"] = "ambiguous" if count else "outside_tolerance"
        samples.append(sample)
    return samples


def parse_sample_point(text):
    xyz = text.split(",")
    if len(xyz) != 3:
        raise argparse.ArgumentTypeError("Expected X,Y,Z in mm")
    try:
        return tuple(number(value) for value in xyz)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inp", type=Path)
    parser.add_argument("--frd", type=Path)
    parser.add_argument("--length-unit", required=True, choices=LENGTH_TO_MM)
    parser.add_argument("--force-unit", required=True, choices=FORCE_TO_N)
    parser.add_argument("--output", type=Path, help="Write the report to a new file")
    parser.add_argument("--check-equilibrium", nargs=2, type=number, metavar=("FORCE_TOL_N", "MOMENT_TOL_NM"),
                        help="Check the final FRD DISP/FORC and signed equilibrium with absolute tolerances")
    parser.add_argument("--sample-point-mm", action="append", type=parse_sample_point, default=[],
                        metavar="X,Y,Z", help="Read a displacement at a global model point (repeatable)")
    parser.add_argument("--sample-tolerance-mm", type=number,
                        help="Maximum coordinate distance to a uniquely matching node")
    parser.add_argument("--face-table", type=Path, help="Candidate faces.json for a C3D10 traction audit")
    parser.add_argument("--loaded-plane", type=int, help="Candidate index of the single loaded planar face")
    parser.add_argument("--fixed-plane", type=int, action="append", default=[],
                        help="Candidate index of a fixed planar face (repeatable)")
    parser.add_argument("--loaded-face", type=int, action="append", default=[],
                        help="Candidate index of a grouped loaded face (repeatable)")
    parser.add_argument("--fixed-face", type=int, action="append", default=[],
                        help="Candidate index of a grouped fixed face (repeatable)")
    parser.add_argument("--face-tolerance-mm", type=number,
                        help="Face geometry tolerance (default: 0.003 mm)")
    args = parser.parse_args()
    equilibrium = args.check_equilibrium is not None
    if equilibrium and (args.frd is None or min(args.check_equilibrium) < 0):
        parser.error("--check-equilibrium requires --frd and nonnegative absolute tolerances")
    if args.sample_point_mm:
        if args.frd is None or args.sample_tolerance_mm is None or args.sample_tolerance_mm < 0:
            parser.error("--sample-point-mm requires --frd and a nonnegative --sample-tolerance-mm")
    elif args.sample_tolerance_mm is not None:
        parser.error("--sample-tolerance-mm requires --sample-point-mm")
    grouped = bool(args.loaded_face or args.fixed_face)
    planar = args.loaded_plane is not None or bool(args.fixed_plane)
    if grouped and planar:
        parser.error("Choose grouped --loaded-face and --fixed-face or the single-load planar options")
    if grouped:
        if args.face_table is None or not args.loaded_face or not args.fixed_face:
            parser.error("Grouped traction audit requires --face-table, --loaded-face and --fixed-face")
    elif planar or args.face_table is not None or args.face_tolerance_mm is not None:
        if args.face_table is None or args.loaded_plane is None or not args.fixed_plane:
            parser.error("Planar traction audit requires --face-table, --loaded-plane and --fixed-plane")
        if args.loaded_plane in args.fixed_plane or len(args.fixed_plane) != len(set(args.fixed_plane)):
            parser.error("Planar traction audit requires distinct face indices")
    try:
        deck = read_deck(args.inp, check_equilibrium=equilibrium)
        if equilibrium:
            increment, time, field, forces = read_static_end_fields(args.frd, deck)
        else:
            field = read_displacement(args.frd, deck.nodes) if args.frd else None
        result = audit(deck, field, args.length_unit, args.force_unit)
        if equilibrium:
            result["equilibrium"] = audit_equilibrium(deck, forces, args.length_unit, args.force_unit,
                                                       *args.check_equilibrium)
            result["equilibrium"].update(increment=increment, step_time=time)
        if args.sample_point_mm:
            result["displacement"]["point_samples"] = sample_displacements(
                deck, field, args.sample_point_mm, args.sample_tolerance_mm, args.length_unit,
            )
        if args.face_table is not None:
            rows = json.loads(args.face_table.read_text(encoding="utf-8-sig"))["faces"]
            faces = {face["face_index"]: face for face in rows}
            require(len(rows) == len(faces), "Duplicate CAD face ID")
            geometry_tolerance = 0.003 if args.face_tolerance_mm is None else args.face_tolerance_mm
            if grouped:
                result["grouped_traction_pairing"] = audit_c3d10_grouped_traction(
                    deck, [faces[index] for index in args.fixed_face], [faces[index] for index in args.loaded_face],
                    args.length_unit, args.force_unit, geometry_tolerance_mm=geometry_tolerance)
            else:
                result["planar_traction_pairing"] = audit_c3d10_planar_traction(
                    deck, [faces[index] for index in args.fixed_plane], faces[args.loaded_plane],
                    args.length_unit, args.force_unit, geometry_tolerance_mm=geometry_tolerance)
        result["inputs"] = {key: {"path": str(path.resolve()), "sha256": digest(path)}
                            for key, path in (("inp", args.inp), ("frd", args.frd),
                                              ("face_table", args.face_table)) if path}
        text = json.dumps(result, indent=2, allow_nan=False) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(text)
        else:
            print(text, end="")
        if equilibrium and (not result["equilibrium"]["passed"] or any(
            key in result and not result[key]["matched"]
            for key in ("planar_traction_pairing", "grouped_traction_pairing")
        )):
            parser.exit(2, "CalculiX equilibrium or requested face pairing failed\n")
    except (ValueError, KeyError, OSError, OverflowError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
