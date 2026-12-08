"""Read signed, piecewise-linear tip-load histories from verified GeoStar beam decks."""

from __future__ import annotations

import argparse
from bisect import bisect_right
from dataclasses import dataclass
from hashlib import sha256
import json
from math import dist, isfinite
from pathlib import Path
import re


COMPONENTS = ("FX", "FY", "FZ", "MX", "MY", "MZ")
FIXED_DOF = ("UX", "UY", "UZ", "RX", "RY", "RZ")
KGF_TO_N = 9.80665
METRES_PER_CM = 0.01
NONLOAD_CARDS = {"MPROP", "RCONST", "CSMATRIX", "TREF", "TOFFSET"}
ACTSET_KEYS = {"LC", "CS", "TC", "TP", "EG", "MP", "RC", "ECS"}


def require(test, message):
    if not test:
        raise ValueError(message)


def real(text):
    value = float(text)
    require(isfinite(value), "Expected finite numeric values.")
    return value


def cards(text):
    fields = []
    start = None
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("C*"):
            continue
        if not fields:
            start = lineno
        fields.extend(re.split(r"[,\s]+", line.rstrip("&").strip().rstrip(",")))
        if not line.endswith("&"):
            yield start, fields[0].upper(), fields[1:]
            fields = []
    require(not fields, f"Unclosed card continuation at line {start}.")


def time_curve(fields):
    require(len(fields) >= 7 and len(fields) % 2 == 1 and fields[0] == "TIME" and fields[2] == "1",
            "Expected a linear CURDEF,TIME multiplier table.")
    curve_id = int(fields[1])
    pairs = tuple((real(x), real(y)) for x, y in zip(fields[3::2], fields[4::2], strict=True))
    require(curve_id > 0 and all(a[0] < b[0] for a, b in zip(pairs, pairs[1:])),
            "Time curve needs a positive ID and strictly increasing times.")
    return curve_id, pairs


@dataclass(frozen=True)
class Load:
    line: int
    node: int
    component: str
    curve_id: int
    amplitude_SI: float


def load_card(line, fields, context):
    require(len(fields) == 3 and fields[1] in COMPONENTS, "Expected one supported FND component at one node.")
    require(context.get("LC") == 1 and context.get("CS") == 0 and context.get("TC", 0) > 0,
            "FND must explicitly use load case 1, global CS 0 and an active positive time curve.")
    node, component, raw = fields
    scale = KGF_TO_N * (METRES_PER_CM if component.startswith("M") else 1)
    return Load(line, int(node), component, context["TC"], real(raw) * scale)


def validate_chain(nodes, elements, support, tip):
    edges = {}
    orientation = set()
    for a, b, orient in elements.values():
        require(len({a, b, orient}) == 3 and {a, b, orient} <= nodes.keys() and dist(nodes[a], nodes[b]) > 0,
                "Each beam element needs two distinct physical joints and a valid orientation node.")
        require(b not in edges.get(a, ()), "Repeated beam connectivity.")
        edges.setdefault(a, set()).add(b)
        edges.setdefault(b, set()).add(a)
        orientation.add(orient)
    require(support != tip and support in edges and tip in edges, "The support and load must be at distinct joints.")
    require(not orientation.intersection(edges) and set(nodes) == set(edges) | orientation,
            "Orientation nodes must be distinct from the connected physical chain.")
    require(len(edges[support]) == len(edges[tip]) == 1 and len(elements) == len(edges) - 1 and
            all(len(neighbours) <= 2 for neighbours in edges.values()), "Expected a single unbranched beam chain.")
    chain = [support]
    visited = {support}
    while chain[-1] != tip:
        candidates = edges[chain[-1]] - visited
        require(len(candidates) == 1, "Beam chain does not connect the clamp to the loaded joint.")
        joint, = candidates
        visited.add(joint)
        chain.append(joint)
    require(len(chain) == len(edges), "Disconnected beam elements.")
    return chain, sorted(orientation)


def parse_deck(data):
    """Parse the verified cm/kgf, single-load-case BEAM3D export dialect."""
    text = data.decode("ascii")
    units = re.findall(r"(?im)^\s*C\*\s*Units\s*=\s*(\d+)\s*$", text)
    require(units == ["2"], "Expected the verified GeoStar Units=2 cm/kgf header.")
    nodes, elements, curves, context = {}, {}, {}, {}
    static_controls = {}
    loads = []
    support = settings = group = None
    for line, kind, fields in cards(text):
        try:
            if kind == "ACTSET":
                require(len(fields) == 2 and fields[0] in ACTSET_KEYS, "Unknown ACTSET state.")
                context[fields[0]] = int(fields[1])
            elif kind == "EGROUP":
                require(group is None and fields[:2] == ["1", "BEAM3D"], "Expected one BEAM3D element group.")
                group = 1
            elif kind == "ND":
                node = int(fields[0])
                require(node > 0 and node not in nodes and len(fields) == 4, "Invalid or repeated ND.")
                nodes[node] = tuple(real(x) * METRES_PER_CM for x in fields[1:])
            elif kind == "EL":
                eid = int(fields[0])
                require(eid > 0 and eid not in elements and fields[1:4] == ["CR", "1", "3"]
                        and len(fields) >= 7 and all(int(x) == 0 for x in fields[7:]),
                        "Expected a unique two-joint, one-orientation-node EL in group 1.")
                elements[eid] = tuple(int(x) for x in fields[4:7])
            elif kind == "DND":
                require(len(fields) == 10 and int(fields[0]) == int(fields[3]) and fields[4] == "1"
                        and tuple([fields[1], *fields[5:]]) == FIXED_DOF and real(fields[2]) == 0 and support is None,
                        "Expected one fully clamped DND joint.")
                support = int(fields[0])
            elif kind == "FND":
                loads.append(load_card(line, fields, context))
            elif kind == "CURDEF":
                key, table = time_curve(fields)
                require(key not in curves, "Duplicate time curve ID.")
                curves[key] = table
            elif kind == "TIMES":
                require(settings is None and len(fields) == 3, "Expected a single TIMES card.")
                settings = tuple(real(x) for x in fields)
            elif kind in ("NL_AUTOSTEP", "NL_CONTROL", "A_NONLINEAR"):
                require(kind not in static_controls, f"Duplicate {kind} card.")
                static_controls[kind] = fields
            elif kind not in NONLOAD_CARDS:
                raise ValueError(f"Card {kind} is outside the verified beam history dialect.")
        except (IndexError, ValueError) as error:
            raise ValueError(f"{kind} at line {line}: {error}") from error

    require(group == 1 and elements and loads and settings is not None, "Incomplete geometry, loads or step definition.")
    require(static_controls.get("A_NONLINEAR", [None])[:1] == ["S"], "Expected a nonlinear static study.")
    start, end, step = settings
    require(start < end and 0 < step <= end - start, "Invalid TIMES range or initial increment.")
    tips = {load.node for load in loads}
    require(len(tips) == 1, "Expected every applied force and moment at one loaded joint.")
    tip, = tips
    chain, orientation = validate_chain(nodes, elements, support, tip)
    for load in loads:
        require(load.curve_id in curves, f"FND at line {load.line} refers to a missing time curve.")
        pairs = curves[load.curve_id]
        require(pairs[0][0] <= start < end <= pairs[-1][0],
                f"Time curve {load.curve_id} does not cover the saved time range.")
        require(all(isfinite(y * load.amplitude_SI) for _, y in pairs),
                f"Time curve {load.curve_id} overflows the SI load.")
    return nodes, elements, curves, loads, settings, static_controls, chain, orientation


def interpolate(pairs, time):
    idx = bisect_right(pairs, time, key=lambda pair: pair[0])
    if idx == len(pairs):
        return pairs[-1][1]
    (left, a), (right, b) = pairs[idx-1:idx+1]
    ratio = (time - left) / (right - left)
    return (1 - ratio) * a + ratio * b


def read_history(data, times=()):
    """Return station topology and exact piecewise-linear signed SI load histories."""
    nodes, elements, curves, loads, (start, end, dt), controls, chain, orientation = parse_deck(data)
    times = tuple(times)
    require(all(isfinite(t) and start <= t <= end for t in times), "Sample times must be inside the saved range.")
    load_rows = []
    used = {load.curve_id for load in loads}
    knots = {t for key in used for t, _ in curves[key] if start <= t <= end}
    for t in sorted(set(times) | knots | {start, end}):
        values = dict.fromkeys(COMPONENTS, 0.0)
        for load in loads:
            values[load.component] += load.amplitude_SI * interpolate(curves[load.curve_id], t)
        require(all(isfinite(x) for x in values.values()), "Sum of coincident load components overflows.")
        load_rows.append(dict(time_s=t, force_N=[values[x] for x in COMPONENTS[:3]],
                              moment_Nm=[values[x] for x in COMPONENTS[3:]]))
    return dict(
        schema_version=1, deck_sha256=sha256(data).hexdigest(), deck_units="cm_kgf_kgf_cm", time_s=[start, end],
        initial_increment_s=dt, nonlinear_cards=controls, root_node=chain[0], tip_node=chain[-1],
        root_xyz_m=nodes[chain[0]], tip_xyz_m=nodes[chain[-1]], fixed_dof=FIXED_DOF,
        chain_nodes=chain, orientation_nodes=orientation, nodes_m=nodes, elements=elements,
        curves=[dict(id=i, time_multiplier=curves[i]) for i in sorted(used)],
        tip_loads_SI=[dict(line=x.line, node=x.node, component=x.component, amplitude_SI=x.amplitude_SI,
                           curve_id=x.curve_id) for x in loads],
        samples=load_rows,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deck", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--time", type=real, action="append", default=[])
    parser.add_argument("--expected-sha256", help="Expected digest of the verified input deck")
    args = parser.parse_args()
    data = args.deck.read_bytes()
    require(args.expected_sha256 is None or sha256(data).hexdigest() == args.expected_sha256.lower(),
            "Input GeoStar deck SHA-256 differs.")
    result = read_history(data, args.time)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
