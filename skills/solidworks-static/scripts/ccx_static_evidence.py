"""Audit a single-step CalculiX tetrahedral deck and its nodal displacement field."""

import argparse
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from hashlib import file_digest
from itertools import combinations
import json
from math import dist, fsum, hypot, isfinite, ulp
from pathlib import Path
from statistics import median
from struct import pack, unpack


LENGTH_TO_MM = {"mm": 1.0, "m": 1000.0, "in": 25.4}
FORCE_TO_N = {"N": 1.0, "kN": 1000.0, "lbf": 4.4482216152605}
TET_NODES = {"C3D4": 4, "C3D10": 10}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def number(text):
    value = float(text.upper().replace("D", "E"))
    require(isfinite(value), f"Nonfinite deck or result value: {text}")
    return value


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


def read_deck(path):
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
                require(key[1] in (1, 2, 3) and key not in loads,
                        f"Expected unique global translational loads at node/DOF {key}")
                loads[key] = number(value)
                groups.setdefault(group, {})[key] = loads[key]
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
    return StaticDeck(nodes, elements, fixed, loads, groups, young, poisson)


def frd_vectors(stream):
    vectors = {}
    labels = []
    for line in stream:
        if line.startswith(" -3"):
            require(vectors, "Empty FRD vector block")
            return vectors, labels
        if line.startswith(" -5"):
            labels.append(line.split()[1])
            continue
        require(line.startswith(" -1") and len(line.rstrip()) >= 49,
                "Expected long-format ASCII FRD nodal vectors")
        node = int(line[3:13])
        require(node > 0 and node not in vectors, f"Invalid or duplicate FRD node {node}")
        vectors[node] = tuple(line[i:i+12].strip() for i in (13, 25, 37))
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inp", type=Path)
    parser.add_argument("--frd", type=Path)
    parser.add_argument("--length-unit", required=True, choices=LENGTH_TO_MM)
    parser.add_argument("--force-unit", required=True, choices=FORCE_TO_N)
    parser.add_argument("--output", type=Path, help="Write the report to a new file")
    args = parser.parse_args()
    try:
        deck = read_deck(args.inp)
        field = read_displacement(args.frd, deck.nodes) if args.frd else None
        result = audit(deck, field, args.length_unit, args.force_unit)
        result["inputs"] = {key: {"path": str(path.resolve()), "sha256": digest(path)}
                            for key, path in (("inp", args.inp), ("frd", args.frd)) if path}
        text = json.dumps(result, indent=2, allow_nan=False) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(text)
        else:
            print(text, end="")
    except (ValueError, KeyError, OSError, OverflowError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
