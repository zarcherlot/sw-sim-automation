"""Replay accepted CalculiX static increments with fixed global nodal loads."""

import argparse
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import json
from math import dist, fsum, hypot, isclose, isfinite, ulp
from pathlib import Path
import re

from ccx_static_evidence import (
    FORCE_TO_N, LENGTH_TO_MM, cells, check_coordinates, digest, frd_vectors, keyword_blocks, number, require, resultant,
)


PASSIVE_KEYWORDS = {
    "HEADING", "ELSET", "MATERIAL", "ELASTIC", "DENSITY",
    "SOLID SECTION", "NODE PRINT", "NODE FILE", "EL FILE", "EL PRINT", "OUTPUT", "TIME POINTS",
}
DEFAULT_RAMP = "CALCULIX DEFAULT STATIC RAMP"
PRINT_HEADER = re.compile(
    r"(displacements|forces|total force|total internal energy)(?:\s+\([^)]*\))?\s+for set (\S+) and time\s+(\S+)",
    re.I,
)


@dataclass
class LoadHistory:
    nodes: dict
    step_end: tuple
    amplitudes: dict
    forces: dict
    fixed_dofs: dict
    shell_boundary_nodes: frozenset | None = None
    element_types: frozenset = frozenset()


def interpolate(curve, time):
    times, values = curve
    require(times[0] <= time <= times[-1]+1e-12, "Time is outside the named amplitude table")
    upper = bisect_right(times, time)
    if upper == len(times):
        return values[-1]
    left, right = times[upper-1], times[upper]
    fraction = (time-left)/(right-left)
    return values[upper-1] + fraction*(values[upper]-values[upper-1])


def s6_boundary_nodes(nodes, elements):
    incident = defaultdict(list)
    used = set()
    for identifier, connectivity in elements.items():
        require(len(set(connectivity)) == 6 and set(connectivity) <= nodes.keys(),
                f"Invalid S6 connectivity for element {identifier}")
        used.update(connectivity)
        a, b, c, ab, bc, ca = connectivity
        for first, last, middle in ((a, b, ab), (b, c, bc), (c, a, ca)):
            incident[tuple(sorted((first, last)))].append(middle)
    require(used == nodes.keys(), "Expected every S6 node to be part of the shell mesh")
    boundary = set()
    for corners, mids in incident.items():
        require(len(mids) <= 2 and len(set(mids)) == 1, "Nonconforming or nonmanifold S6 edge")
        if len(mids) == 1:
            boundary.update((*corners, mids[0]))
    require(boundary, "Expected exterior S6 edges")
    return frozenset(boundary)


def read_history_deck(path):
    nodes, amplitudes, assignments = {}, {}, {}
    node_sets = {}
    boundaries = []
    step_end = []
    in_step = False
    step_duration = None
    step_loads = {}
    element_types = set()
    shell_elements = {}
    shell_element_sets, shell_section_sets = set(), set()
    with path.open(encoding="utf-8-sig") as stream:
        for name, options, raw in keyword_blocks(stream):
            rows = [cells(line) for line in raw if not line.startswith("**")]
            if name == "STEP":
                require(not in_step and options.get("NLGEOM") in ("", "YES") and options.keys() <= {"NLGEOM", "INC"},
                        "Expected a finite-deformation static step")
                in_step = True
                step_duration = None
                step_loads = {}
            elif name == "STATIC":
                require(in_step and step_duration is None and not options and len(rows) == 1
                        and 2 <= len(rows[0]) <= 4, "Expected explicit automatic static stepping data")
                initial, step_duration, *_ = map(number, rows[0])
                require(initial > 0 and step_duration > 0, "Invalid static step duration or increment")
            elif name == "END STEP":
                require(in_step and step_duration is not None, "Missing static step procedure")
                if not step_end:
                    require(step_loads, "Expected fixed global loads assigned in the first step")
                    assignments = step_loads
                else:
                    require(not step_loads or step_loads == assignments,
                            "Later CLOAD cards must reissue the complete, unchanged first-step assignment")
                step_end.append((step_end[-1] if step_end else 0.) + step_duration)
                in_step = False
            elif name == "AMPLITUDE":
                label = options.get("NAME")
                require(not in_step and label and label not in amplitudes and options.get("TIME") == "TOTAL TIME"
                        and options.keys() == {"NAME", "TIME"}, "Expected a unique linear total-time amplitude")
                values = [number(value) for line in rows for value in line]
                require(len(values) >= 4 and len(values) % 2 == 0, "Expected amplitude time/value pairs")
                t, s = tuple(values[::2]), tuple(values[1::2])
                require(all(a < b for a, b in zip(t, t[1:])), "Amplitude times must increase")
                amplitudes[label] = t, s
            elif name == "CLOAD":
                label = options.get("AMPLITUDE")
                supported = not options or (options.keys() == {"AMPLITUDE"} and label in amplitudes)
                require(in_step and step_duration is not None and supported and rows,
                        "Expected global CLOAD with a named total-time amplitude or the single-step default ramp")
                for node, dof, value in rows:
                    key = int(node), int(dof)
                    require(key[0] in nodes and key[1] in (1, 2, 3) and key not in step_loads,
                            "Missing node, repeated force component or unsupported translational degree of freedom")
                    step_loads[key] = number(value), label
            elif name == "ELEMENT":
                kind = options.get("TYPE")
                element_types.add(kind)
                if kind == "S6":
                    require(not in_step and options.keys() == {"TYPE", "ELSET"} and options["ELSET"] and rows,
                            "Expected explicit S6 elements in a named element set")
                    shell_element_sets.add(options["ELSET"])
                    for row in rows:
                        require(len(row) == 7, "Expected an element ID and six S6 node IDs")
                        identifier, *connectivity = map(int, row)
                        require(identifier > 0 and identifier not in shell_elements, "Invalid or duplicate S6 element")
                        shell_elements[identifier] = connectivity
            elif name == "SHELL SECTION":
                require(not in_step and {"MATERIAL", "ELSET"} <= options.keys() <= {"MATERIAL", "ELSET", "OFFSET"}
                        and options["MATERIAL"] and options["ELSET"] and options["ELSET"] not in shell_section_sets
                        and number(options.get("OFFSET", "0")) == 0
                        and len(rows) == 1 and len(rows[0]) == 1 and number(rows[0][0]) > 0,
                        "Expected a centered single-layer shell section with positive thickness")
                shell_section_sets.add(options["ELSET"])
            elif name == "NODE":
                require(not in_step and options.keys() <= {"NSET", "SYSTEM"} and options.get("SYSTEM", "R") == "R",
                        "Expected explicit global Cartesian nodes")
                for node, x, y, z in rows:
                    identifier = int(node)
                    require(identifier > 0 and identifier not in nodes, "Invalid or duplicate node identifier")
                    nodes[identifier] = tuple(map(number, (x, y, z)))
                    if "NSET" in options:
                        node_sets.setdefault(options["NSET"], set()).add(identifier)
            elif name == "NSET":
                require(options.keys() == {"NSET"} and options["NSET"], "Expected an explicit node list")
                node_sets.setdefault(options["NSET"], set()).update(int(v) for row in rows for v in row)
            elif name == "BOUNDARY":
                require(not in_step and not options and all(len(row) in (2, 3, 4)
                        and (len(row) < 4 or not row[3] or number(row[3]) == 0) for row in rows),
                        "Expected homogeneous boundary conditions throughout the steps")
                boundaries.extend(rows)
            else:
                require(name in PASSIVE_KEYWORDS, f"Unsupported load-history keyword: {name}")
    require(nodes and assignments and step_end and not in_step, "Incomplete nonlinear history deck")
    if any(label is None for _, label in assignments.values()):
        require(len(step_end) == 1 and all(label is None for _, label in assignments.values())
                and DEFAULT_RAMP not in amplitudes,
                "Unlabelled CLOAD requires a single static step with no mixed amplitude assignments")
        amplitudes[DEFAULT_RAMP] = (0., step_end[0]), (0., 1.)
        assignments = {key: (value, DEFAULT_RAMP) for key, (value, _) in assignments.items()}
    shell_boundary = None
    if shell_elements or shell_section_sets:
        require(element_types == {"S6"} and shell_elements and shell_section_sets == shell_element_sets,
                "Expected only S6 elements with a centered section for each element set")
        shell_boundary = s6_boundary_nodes(nodes, shell_elements)
    curves = {label: amplitudes[label] for _, label in assignments.values()}
    for times, values in curves.values():
        require(times[0] == 0 and values[0] == 0 and times[-1]+1e-12 >= step_end[-1],
                "Applied amplitudes must start at zero load and span all steps")
    fixed = {}
    for target, first, *rest in boundaries:
        scope = {int(target)} if target.isdecimal() else node_sets.get(target.upper())
        require(scope and scope <= nodes.keys(), "Missing boundary node or set")
        lo = int(first)
        hi = int(rest[0]) if rest and rest[0] else lo
        require(1 <= lo <= hi <= (6 if shell_boundary is not None else 3),
                "Expected translational restraints or supported S6 clamp degrees of freedom")
        for node in scope:
            fixed.setdefault(node, set()).update(range(lo, hi+1))
    return LoadHistory(nodes, tuple(step_end), curves, assignments, fixed, shell_boundary, frozenset(element_types))


def printed_half_unit(value):
    """Half of the last displayed decimal digit in a CalculiX number."""
    exponent = Decimal(value.upper().replace("D", "E")).as_tuple().exponent
    return 0.5*10.**exponent


def accepted_increments(path, step_end):
    accepted, attempts = [], []
    last_step = last_inc = 0
    last_time = last_roundoff = 0.
    with path.open(encoding="ascii") as stream:
        for line in stream:
            row = line.split()
            if not row or not row[0].isdigit():
                continue
            require(len(row) == 7, "Unexpected CalculiX STA row")
            step, inc, attempt, iters = (int(v.rstrip("U")) for v in row[:4])
            time, step_time, size = map(number, row[4:])
            require(1 <= step <= len(step_end) and inc > 0 and attempt > 0 and iters >= 0,
                    "Invalid step or increment number in STA")
            item = {"step": step, "increment": inc, "attempt": attempt, "iterations": iters,
                    "total_time": time, "step_time": step_time, "increment_size": size}
            if row[2].endswith("U"):
                attempts.append(item)
                continue
            start = step_end[step-2] if step > 1 else 0.
            total_roundoff, step_roundoff, size_roundoff = map(printed_half_unit, row[4:])
            slop = 8*ulp(max(abs(time),abs(start),abs(last_time)))
            require(size > 0 and time > last_time
                    and abs(time-last_time-size) <= total_roundoff+last_roundoff+size_roundoff+slop
                    and 0 < step_time <= step_end[step-1]-start+step_roundoff+slop
                    and abs(time-start-step_time) <= total_roundoff+step_roundoff+slop,
                    "STA times are inconsistent with the deck's step intervals")
            if step != last_step:
                require(step == last_step+1 and inc == 1 and abs(last_time-start) <= last_roundoff+slop,
                        "Incomplete preceding step")
                last_inc = 0
            require(inc == last_inc+1, "Missing or duplicate accepted increment")
            accepted.append(item)
            last_step, last_inc, last_time, last_roundoff = step, inc, time, total_roundoff
    require(last_step == len(step_end) and abs(last_time-step_end[-1]) <= last_roundoff+8*ulp(step_end[-1]),
            "STA did not reach the final requested step")
    return accepted, attempts


def printed_vectors(path, names):
    results = {}
    step = increment = None
    vectors = None
    with path.open(encoding="ascii") as stream:
        for line in stream:
            line = line.strip()
            if line.startswith("S T E P"):
                step = int(line.split()[-1])
                increment = None
                vectors = None
            elif line.startswith("INCREMENT"):
                increment = int(line.split()[-1])
                vectors = None
            elif header := PRINT_HEADER.fullmatch(line):
                kind, name, time = header.groups()
                key = kind.lower(), name.upper()
                vectors = None
                if key in names:
                    require(step is not None and increment is not None, "Missing DAT step or increment header")
                    increment_data = results.setdefault((step, increment), {})
                    require(key not in increment_data, "Duplicate requested DAT print block")
                    vectors = {}
                    increment_data[key] = (number(time), vectors)
            elif vectors is not None and line:
                fields = line.split()
                if kind.lower() in ("displacements", "forces") and len(fields) == 4 and fields[0].isdigit():
                    node = int(fields[0])
                    require(node not in vectors, "Duplicate node in a print block")
                    vectors[node] = tuple(map(number, fields[1:]))
                elif kind.lower().startswith("total"):
                    size = 3 if kind.lower() == "total force" else 1
                    require(len(fields) == size, "Expected one aggregate DAT print row")
                    vectors[None] = tuple(map(number, fields))
                    vectors = None
    return results


def nodal_loads(deck, time, force_to_n):
    scales = {label: interpolate(curve, time) for label, curve in deck.amplitudes.items()}
    return scales, {key: value * scales[label] * force_to_n for key, (value, label) in deck.forces.items()}


def probe_displacements(probes, field, length_to_mm, source):
    values = {}
    for name, probe in probes.items():
        weights = probe.get("node_weights")
        if weights is None:
            weights = [(probe["node"], 1.)]
        require(all(node in field for node, _ in weights), f"A physical probe is missing from the {source} set")
        component = probe["component_index"]
        values[name] = length_to_mm * fsum(weight * float(field[node][component]) for node, weight in weights)
    return values


def calculate_history(deck, accepted, dat, displacement_set, reaction_set, length_to_m, force_to_n,
                      probes=None, energy_set=None):
    disp_key = "displacements", displacement_set.upper()
    reaction_key = "forces", reaction_set.upper() if reaction_set else ""
    sum_reaction_key = "total force", reaction_key[1]
    energy_key = "total internal energy", energy_set.upper() if energy_set else ""
    prints = printed_vectors(dat, {disp_key, reaction_key, sum_reaction_key, energy_key}) if dat else {}
    probes = probes or {}
    if dat:
        require(prints.keys() == {(r["step"], r["increment"]) for r in accepted},
                "Requested DAT blocks do not cover every accepted increment")
    previous_load = dict.fromkeys(deck.forces, 0.)
    loaded_nodes = {node for node, _ in deck.forces}
    shell = deck.shell_boundary_nodes is not None
    if reaction_set:
        dofs = set(range(1, 7)) if shell else {1, 2, 3}
        require(deck.fixed_dofs and all(fixed == dofs for fixed in deck.fixed_dofs.values())
                and loaded_nodes.isdisjoint(deck.fixed_dofs), "Reaction closure requires full clamps and separate load nodes")
    previous_u = dict.fromkeys(loaded_nodes, (0., 0., 0.))
    last_increment_by_step = {row["step"]: row["increment"] for row in accepted}
    work = 0.
    for row in accepted:
        step, increment, time = row["step"], row["increment"], row["total_time"]
        record = prints[step, increment] if dat else {}
        amplitude_time = time
        if dat:
            require(disp_key in record and (not reaction_set or reaction_key in record)
                    and (not energy_set or energy_key in record), "A requested DAT block is absent")
            require(all(isclose(t, time, rel_tol=6e-6) for t, _ in record.values()), "DAT and STA times differ")
            amplitude_time = record[disp_key][0]
        # A completed step ends at the exact deck endpoint, with no rounding from STA or DAT.
        if increment == last_increment_by_step[step]:
            amplitude_time = deck.step_end[step-1]
        scales, force = nodal_loads(deck, amplitude_time, force_to_n)
        applied, reference_moment = resultant(deck.nodes, force)
        row["load_replay_total_time"] = amplitude_time
        row["amplitude"] = scales
        row["force_N"] = applied
        row["moment_reference_Nm"] = [v*length_to_m for v in reference_moment]
        if not dat:
            continue
        _, u = record[disp_key]
        require(loaded_nodes <= u.keys(), "Missing displacement at a loaded degree of freedom")
        if probes:
            row["probe_displacements_mm"] = probe_displacements(probes, u, length_to_m*1000, "DAT")
        work += 0.5 * length_to_m * fsum(
            (value+previous_load[node,dof])*(u[node][dof-1]-previous_u[node][dof-1])
            for (node,dof), value in force.items()
        )
        previous_load, previous_u = force, u
        deformed_nodes = {node: tuple(a+b for a,b in zip(deck.nodes[node], u[node], strict=True)) for node in loaded_nodes}
        _, applied_moment = resultant(deformed_nodes, force)
        row["work_J"] = work
        row["moment_loaded_configuration_Nm"] = [v*length_to_m for v in applied_moment]
        if energy_set:
            energy_record = record[energy_key][1]
            require(None in energy_record, "Missing total internal energy value")
            row["internal_energy_J"] = energy_record[None][0]*force_to_n*length_to_m
            row["work_minus_internal_energy_J"] = work-row["internal_energy_J"]
        if reaction_set:
            add_support_reaction(row, record[reaction_key][1], record.get(sum_reaction_key), deck, applied_moment,
                                 length_to_m, force_to_n)
    return accepted


def add_support_reaction(row, reaction, printed_aggregate, deck, applied_moment, length_to_m, force_to_n):
    require(reaction.keys() == deck.fixed_dofs.keys(), "Reaction set must cover every clamped node")
    nodal_total, moment = resultant(deck.nodes, {(node,dof): value*force_to_n for node, vec in reaction.items()
                                                 for dof, value in enumerate(vec, 1)})
    total = nodal_total
    if printed_aggregate is not None:
        printed_total = printed_aggregate[1]
        require(None in printed_total, "Missing total support reaction value")
        total = [v*force_to_n for v in printed_total[None]]
        # Allow for rounding of each individual printed component and of the reported total.
        rounding = [6e-7*(abs(net)+force_to_n*fsum(abs(r[d]) for r in reaction.values()))
                    for d, net in enumerate(total)]
        require(all(abs(a-b) <= max(tol,1e-9) for a,b,tol in zip(total,nodal_total,rounding,strict=True)),
                "Printed total reaction differs from the rounded nodal force sum")
        row["reaction_from_rounded_nodal_rows_N"] = nodal_total
    row["reaction_N"] = total
    row["force_residual_N"] = hypot(*(a+b for a,b in zip(total,row["force_N"],strict=True)))
    # Shell RF supplies forces at constrained translations. Rotational reactions are unavailable here.
    row["moment_residual_Nm"] = None if deck.shell_boundary_nodes is not None else length_to_m*hypot(
        *(a+b for a,b in zip(moment,applied_moment,strict=True))
    )


def bind_probes(deck, specifications, length_to_mm, tolerance_mm):
    require(isfinite(tolerance_mm) and tolerance_mm > 0, "Probe tolerance in mm must be positive and finite")
    probes = {}
    xyz_mm = {node: tuple(v*length_to_mm for v in point) for node,point in deck.nodes.items()}
    for name, x, y, z, specified_component in specifications:
        component = specified_component.upper()
        require(name and name not in probes and component in ("UX", "UY", "UZ"),
                "Expected a unique probe name and a global UX, UY or UZ component")
        requested = tuple(map(number, (x,y,z)))
        matches = [node for node, point in xyz_mm.items() if dist(requested, point) <= tolerance_mm]
        require(len(matches) == 1, f"Probe {name} has {len(matches)} nodes within the specified reference tolerance")
        node = matches[0]
        require(deck.shell_boundary_nodes is None or node in deck.shell_boundary_nodes,
                f"Probe {name} is not an exterior S6 node")
        probes[name] = {"node":node,"reference_xyz_mm":requested,"mesh_xyz_mm":xyz_mm[node],
                        "distance_mm":dist(requested,xyz_mm[node]),"component":component,
                        "component_index":"XYZ".index(component[1])}
    return probes


def bind_weighted_probes(deck, path, length_to_mm, tolerance_mm, probes):
    """Bind an independently checked FE interpolation to the same undeformed physical point."""
    require(isfinite(tolerance_mm) and tolerance_mm > 0, "Probe tolerance in mm must be positive and finite")
    request = json.loads(path.read_text(encoding="utf-8-sig"))
    require(isinstance(request, dict) and request.get("schema_version") == 1
            and isinstance(request.get("probes"), list) and request["probes"], "Expected weighted probe schema_version 1")
    for item in request["probes"]:
        require(isinstance(item, dict), "Each weighted probe must be an object")
        name, component = item.get("name"), item.get("component")
        require(isinstance(name, str) and name and name not in probes and component in ("UX", "UY", "UZ"),
                "Expected a unique weighted probe name and global UX, UY or UZ")
        weights = item.get("node_weights")
        require(isinstance(weights, list) and weights and all(isinstance(pair, list) and len(pair) == 2
                and type(pair[0]) is int and pair[0] in deck.nodes for pair in weights),
                "Weighted probes need node/weight pairs on the deck mesh")
        require(len({node for node, _ in weights}) == len(weights), "Weighted probe node IDs must be unique")
        weights = [(node, number(str(value))) for node, value in weights]
        require(isclose(fsum(value for _, value in weights), 1., abs_tol=1e-10, rel_tol=0),
                "Weighted probe coefficients must sum to one")
        raw_point = item.get("reference_xyz_mm")
        require(isinstance(raw_point, list) and len(raw_point) == 3, "Expected the physical XYZ probe position in mm")
        position = tuple(number(str(value)) for value in raw_point)
        projected = [length_to_mm * fsum(weight * deck.nodes[node][axis] for node, weight in weights) for axis in range(3)]
        distance = dist(projected, position)
        require(distance <= tolerance_mm, f"Weighted probe {name} does not reconstruct the physical position")
        probes[name] = {"node_weights": weights, "reference_xyz_mm": position, "mesh_xyz_mm": projected,
                        "distance_mm": distance, "component": component, "component_index": "XYZ".index(component[1])}
    return probes


def frd_nonlinear_vectors(path, deck, requested):
    labels_by_field = {
        "DISP": ["D1", "D2", "D3"], "FORC": ["F1", "F2", "F3"],
        "NDTEMP": ["T"], "STRESS": ["SXX", "SYY", "SZZ", "SXY", "SYZ", "SZX"],
    }
    require(set(requested) <= labels_by_field.keys(), "Unsupported nonlinear FRD field")
    coords_checked = False
    identity = time = None
    with path.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("    2C"):
                require(not coords_checked, "Expected one FRD reference geometry block")
                coordinates, _ = frd_vectors(stream)
                check_coordinates(coordinates, deck.nodes)
                coords_checked = True
            elif line.startswith("    1PSTEP"):
                fields = line.split()
                require(len(fields) == 4, "Expected an FRD step and increment identifier")
                _, _, increment, step = fields
                identity = int(step), int(increment)
                time = None
            elif line.startswith("  100CL"):
                # Full ASCII records have a 5-column case and a 12-column abscissa.
                # At a full-width time those fields touch without a separator.
                if line[7:12].strip().isdecimal() and line[24:36].strip().isdecimal():
                    time = number(line[12:24])
                else:
                    fields = line.split()
                    require(len(fields) >= 3, "Missing FRD time")
                    time = number(fields[2])
            elif line.startswith(" -4"):
                field = line.split()[1]
                if field in requested:
                    require(coords_checked and identity is not None and time is not None,
                            "FRD nodal field has no verified geometry, step or time")
                    expected = labels_by_field[field]
                    values, labels = frd_vectors(stream, len(expected))
                    require(labels[:len(expected)] == expected and values.keys() == deck.nodes.keys(),
                            f"FRD {field} does not cover the original XYZ mesh")
                    yield identity, time, field, {node: tuple(map(number, vector)) for node, vector in values.items()}


def check_frd_probes(path, deck, history, probes, length_to_mm):
    """Cross-read matched probe fields by step, increment and time in a long-format ASCII FRD."""
    expected = {(r["step"], r["increment"]): r for r in history}
    matched = set()
    largest_delta = 0.
    for identity, time, _, values in frd_nonlinear_vectors(path, deck, {"DISP"}):
        require(identity in expected and identity not in matched, "FRD DISP lacks a unique accepted step or increment")
        row = expected[identity]
        require(isclose(time, row["load_replay_total_time"], rel_tol=6e-6), "FRD and DAT/STA times differ")
        for name, frd_value in probe_displacements(probes, values, length_to_mm, "FRD").items():
            dat_value = row["probe_displacements_mm"][name]
            require(isclose(frd_value, dat_value, rel_tol=6e-6, abs_tol=1e-9),
                    f"FRD and DAT differ for probe {name} at accepted increment {identity}")
            largest_delta = max(largest_delta, abs(frd_value-dat_value))
        matched.add(identity)
    require(matched == expected.keys(), "FRD DISP does not cover every accepted increment")
    return {"steps_checked":len(matched),"max_probe_component_delta_mm":largest_delta}


def c3d15_reaction(row, deck, net_force, displacement, applied, applied_moment, length_to_m, force_to_n):
    fixed = {(node, dof) for node, dofs in deck.fixed_dofs.items() for dof in dofs}
    # CalculiX FORC is the total external nodal force, including each concentrated force.
    reactions = {(node, dof): net_force[node][dof-1]*force_to_n - applied.get((node, dof), 0.)
                 for node, dof in fixed}
    deformed = {node: tuple(a+b for a,b in zip(deck.nodes[node], displacement[node], strict=True))
                for node in deck.fixed_dofs}
    total, moment = resultant(deformed, reactions)
    row["reaction_N"] = total
    row["force_residual_N"] = hypot(*(a+b for a,b in zip(total,row["force_N"],strict=True)))
    row["reaction_moment_loaded_configuration_Nm"] = [length_to_m*v for v in moment]
    row["moment_residual_Nm"] = length_to_m*hypot(*(a+b for a,b in zip(moment,applied_moment,strict=True)))
    row["max_fixed_displacement_mm"] = 1000*length_to_m*max(abs(displacement[n][d-1]) for n,d in fixed)
    row["max_free_force_residual_N"] = max(
        (abs(value*force_to_n - applied.get((n,d), 0.)) for n,vec in net_force.items()
         for d,value in enumerate(vec, 1) if (n,d) not in fixed), default=0.
    )


def replay_saved_frd(path, deck, history, probes, length_to_mm, force_to_n, reactions):
    """Bind sparse saved fields and keep the force path at unsaved accepted increments."""
    expected = {(r["step"], r["increment"]): r for r in history}
    requested = {"DISP", "FORC"} if reactions else {"DISP"}
    pending = {}
    saved = []
    length_to_m = length_to_mm / 1000
    loaded = {node for node, _ in deck.forces}
    c3d15 = deck.element_types == {"C3D15"}
    if reactions:
        full_clamp = all(dofs == {1,2,3} for dofs in deck.fixed_dofs.values()) and loaded.isdisjoint(deck.fixed_dofs)
        require(deck.shell_boundary_nodes is None and deck.fixed_dofs and (c3d15 or full_clamp),
                "FRD support forces require C3D15 or a fully clamped solid with disjoint load nodes")
    previous_load = dict.fromkeys(deck.forces, 0.)
    previous_u = dict.fromkeys(loaded, (0., 0., 0.))
    work = 0.
    for identity, time, field, table in frd_nonlinear_vectors(path, deck, requested):
        require(identity in expected, "FRD field does not belong to an STA accepted increment")
        row = expected[identity]
        require(isclose(time, row["load_replay_total_time"], rel_tol=6e-6), "FRD and STA times differ")
        require(not saved or identity > (saved[-1]["step"], saved[-1]["increment"]), "FRD output order or duplicate field")
        selected = pending.setdefault(identity, {})
        require(field not in selected, "Repeated FRD field")
        selected[field] = table
        if selected.keys() != requested:
            continue
        u = selected["DISP"]
        _, force = nodal_loads(deck, row["load_replay_total_time"], force_to_n)
        sampled = {**row, "frd_total_time": time}
        sampled["probe_displacements_mm"] = probe_displacements(probes, u, length_to_mm, "FRD")
        work += 0.5 * length_to_m * fsum(
            (value + previous_load[node,dof]) * (u[node][dof-1] - previous_u[node][dof-1])
            for (node,dof), value in force.items()
        )
        sampled["trapezoidal_work_over_saved_fields_J"] = work
        previous_load = force
        previous_u = {node: u[node] for node in loaded}
        deformed = {node: tuple(a+b for a,b in zip(deck.nodes[node], u[node], strict=True)) for node in loaded}
        _, applied_moment = resultant(deformed, force)
        sampled["moment_loaded_configuration_Nm"] = [v * length_to_m for v in applied_moment]
        if reactions and c3d15:
            c3d15_reaction(sampled, deck, selected["FORC"], u, force, applied_moment, length_to_m, force_to_n)
        elif reactions:
            fixed = {node: selected["FORC"][node] for node in deck.fixed_dofs}
            add_support_reaction(sampled, fixed, None, deck, applied_moment, length_to_m, force_to_n)
            sampled["max_fixed_displacement_mm"] = length_to_mm * max(hypot(*u[node]) for node in fixed)
        saved.append(sampled)
        del pending[identity]
    require(saved and not pending, "Missing or incomplete saved FRD output")
    return saved


def match_accepted_forces(increments, targets, component, tolerance_n):
    require(isfinite(tolerance_n) and tolerance_n > 0, "Force match tolerance in N must be positive and finite")
    axis = "XYZ".index(component)
    matches = []
    for target in targets:
        require(isfinite(target), "Target force must be finite")
        rows = [row for row in increments if abs(row["force_N"][axis]-target) <= tolerance_n]
        require(len(rows) == 1, f"Target force {target:g} N has {len(rows)} matching accepted increments")
        matches.append({"requested_force_N":target,"component":component,**rows[0]})
    return matches

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("deck", "sta", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--dat", type=Path)
    parser.add_argument("--displacement-set")
    parser.add_argument("--reaction-set")
    parser.add_argument("--energy-set", help="Element set with DAT total internal energy output")
    parser.add_argument("--frd", type=Path, help="ASCII XYZ nodal fields on the original mesh")
    parser.add_argument("--frd-reactions", action="store_true", help="Replay FORC for C3D15 or fully clamped solid supports")
    parser.add_argument("--probe", nargs=5, action="append", default=[], metavar=("NAME","X_MM","Y_MM","Z_MM","UX_UY_UZ"))
    parser.add_argument("--weighted-probes", type=Path, help="Schema 1 interpolation weights on the verified mesh")
    parser.add_argument("--probe-tolerance-mm", type=float, default=5e-5)
    parser.add_argument("--sample-force-N", action="append", type=float, default=[], dest="force_samples")
    parser.add_argument("--force-component", choices=("X","Y","Z"))
    parser.add_argument("--force-match-tolerance-N", type=float, default=1e-6, dest="force_tolerance")
    parser.add_argument("--length-unit", choices=LENGTH_TO_MM, required=True)
    parser.add_argument("--force-unit", choices=FORCE_TO_N, required=True)
    for name in ("deck", "sta", "dat", "frd", "weighted-probes"):
        parser.add_argument(f"--expected-{name}-sha256")
    args = parser.parse_args()
    try:
        have_probes = bool(args.probe or args.weighted_probes)
        require(bool(args.dat) == bool(args.displacement_set) and (not (args.reaction_set or args.energy_set) or args.dat),
                "Provide DAT with the displacement set for printed reaction or energy")
        require(not have_probes or args.dat or args.frd, "Probe replay requires DAT or FRD")
        require(not (args.dat and args.frd) or have_probes, "FRD and DAT cross-read requires a physical probe")
        require(not args.frd_reactions or (args.frd and not args.dat), "Use FRD support reactions with FRD-only replay")
        require(bool(args.force_samples) == bool(args.force_component), "Supply a global force component for the sample loads")
        inputs = {}
        for name in ("deck", "sta", "dat", "frd", "weighted_probes"):
            path = getattr(args, name)
            expected = getattr(args, f"expected_{name}_sha256")
            if path:
                stamp = digest(path)
                require(expected is None or expected.lower() == stamp, f"{name} input SHA-256 mismatch")
                inputs[name] = {"path": path.resolve().as_posix(), "sha256": stamp}
            else:
                require(expected is None, f"Expected {name} file for SHA-256")
        deck = read_history_deck(args.deck)
        accepted, cutbacks = accepted_increments(args.sta, deck.step_end)
        length_to_mm = LENGTH_TO_MM[args.length_unit]
        probes = bind_probes(deck, args.probe, length_to_mm, args.probe_tolerance_mm) if args.probe else {}
        if args.weighted_probes:
            bind_weighted_probes(deck, args.weighted_probes, length_to_mm, args.probe_tolerance_mm, probes)
        history = calculate_history(deck, accepted, args.dat, args.displacement_set or "", args.reaction_set,
                                    length_to_mm/1000, FORCE_TO_N[args.force_unit], probes, args.energy_set)
        saved_fields = None
        frd_check = None
        if args.frd:
            if args.dat:
                frd_check = check_frd_probes(args.frd, deck, history, probes, length_to_mm)
            else:
                saved_fields = replay_saved_frd(args.frd, deck, history, probes, length_to_mm,
                                                FORCE_TO_N[args.force_unit], args.frd_reactions)
        matches = []
        if args.force_samples:
            matches = match_accepted_forces(saved_fields or history, args.force_samples, args.force_component, args.force_tolerance)
        for name, pin in inputs.items():
            require(digest(getattr(args, name)) == pin["sha256"], f"{name} changed during the replay")
        receipt = {"schema": "calculix-nonlinear-load-history/1", "inputs": inputs,
                   "length_unit": args.length_unit, "force_unit": args.force_unit,
                   "step_end_total_time": deck.step_end, "cutbacks": cutbacks, "increments": history}
        if deck.shell_boundary_nodes is not None:
            receipt["mesh_type"] = "S6"
            receipt["support_moment_scope"] = "RF lists forces, with no rotational support reactions"
        if probes:
            receipt["probes"] = probes
        if matches:
            receipt["accepted_force_samples"] = matches
        if frd_check:
            receipt["frd_probe_check"] = frd_check
        if saved_fields:
            receipt["frd_saved_frames"] = saved_fields
            receipt["frd_saved_frame_scope"] = "saved ASCII FRD increments, with work integrated over the saved fields"
            if args.frd_reactions and deck.element_types == {"C3D15"}:
                receipt["support_moment_scope"] = "C3D15 constrained translational reactions about the deformed coordinates"
        with args.output.open("x", encoding="utf-8", newline="\n") as file:
            json.dump(receipt, file, indent=2, allow_nan=False)
            file.write("\n")
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
