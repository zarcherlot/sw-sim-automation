"""Audit global signed SX at accepted uniform-temperature CalculiX states."""

import argparse
from dataclasses import dataclass
import json
from math import isclose
from pathlib import Path

from ccx_nonlinear_history import accepted_increments, frd_nonlinear_vectors, interpolate
from ccx_static_evidence import cells, digest, keyword_blocks, number, require


PASSIVE_CARDS = {
    "HEADING", "ELSET", "NSET", "MATERIAL", "ELASTIC", "EXPANSION", "DENSITY", "SOLID SECTION", "BOUNDARY",
    "EL FILE", "NODE FILE", "EL PRINT", "NODE PRINT", "OUTPUT", "TIME POINTS",
}


@dataclass(frozen=True)
class ThermalRamp:
    nodes: dict
    elements: dict
    end_time: float
    initial_temperature: float
    base_temperature: float
    amplitude: tuple
    nlgeom: bool


def thermal_ramp(deck):
    """Read one static step, an inline C3D10 mesh and one whole-mesh temperature ramp."""
    with deck.open(encoding="utf-8-sig") as stream:
        blocks = list(keyword_blocks(stream))
    active = {"NODE", "ELEMENT", "STEP", "STATIC", "END STEP",
              "INITIAL CONDITIONS", "AMPLITUDE", "TEMPERATURE"}
    unsupported = {name for name, _, _ in blocks} - active - PASSIVE_CARDS
    require(not unsupported, f"Unsupported CalculiX cards: {', '.join(sorted(unsupported))}")
    names = [name for name, _, _ in blocks]
    require(names.count("STEP") == names.count("END STEP") == 1, "Expected exactly one complete step")
    start, end = names.index("STEP"), names.index("END STEP")
    require(start < end and names.count("STATIC") == names.count("TEMPERATURE") == 1 and
            start < names.index("STATIC") < names.index("TEMPERATURE") < end,
            "Expected one static step with one prescribed temperature")

    def block(name):
        found = [(options, [cells(row) for row in rows if not row.startswith("**")])
                 for tag, options, rows in blocks if tag == name]
        require(len(found) == 1, f"Expected one {name} card")
        return found[0]

    step, _ = block("STEP")
    require(step.get("NLGEOM", "NO") in ("", "YES", "NO"), "Unsupported NLGEOM setting")
    _, step_rows = block("STATIC")
    require(len(step_rows) == 1 and len(step_rows[0]) >= 2, "Missing explicit STATIC step duration")
    end_time = number(step_rows[0][1])
    require(end_time > 0, "Expected positive step duration")

    node_options, node_rows = block("NODE")
    all_nodes = node_options.get("NSET")
    require(all_nodes and node_options.keys() == {"NSET"}, "Expected inline global nodes in a single NSET")
    require(all(options.get("NSET") != all_nodes for name, options, _ in blocks if name == "NSET"),
            "The temperature node set must be defined entirely by the inline NODE card")
    nodes = {}
    for node, *xyz in node_rows:
        identifier = int(node)
        require(identifier > 0 and identifier not in nodes and len(xyz) == 3, "Invalid NODE record")
        nodes[identifier] = tuple(map(number, xyz))
    require(nodes, "Missing deck nodes")
    elements = {}
    for name, options, raw in blocks:
        if name != "ELEMENT":
            continue
        require(options.get("TYPE") == "C3D10" and options.keys() <= {"TYPE", "ELSET"},
                "Expected only inline C3D10 elements")
        for row in raw:
            if row.startswith("**"):
                continue
            identifier, *connectivity = map(int, cells(row))
            require(identifier > 0 and identifier not in elements and len(set(connectivity)) == len(connectivity) == 10
                    and set(connectivity) <= nodes.keys(), "Invalid C3D10 connectivity")
            elements[identifier] = tuple(connectivity)
    require(elements and {node for element in elements.values() for node in element} == nodes.keys(),
            "C3D10 deck does not use every node")

    initial, initial_rows = block("INITIAL CONDITIONS")
    temperature, temperature_rows = block("TEMPERATURE")
    require(initial == {"TYPE": "TEMPERATURE"} and temperature.keys() == {"AMPLITUDE"},
            "Expected explicitly initialized nodes and a named temperature amplitude")
    require(all(len(rows) == 1 and len(rows[0]) == 2 and rows[0][0].upper() == all_nodes
                for rows in (initial_rows, temperature_rows)),
            "Expected one whole-mesh temperature value on each card")
    initial_temperature = number(initial_rows[0][1])
    base = number(temperature_rows[0][1])
    amplitude, curve_rows = block("AMPLITUDE")
    require(amplitude == {"NAME": temperature["AMPLITUDE"], "TIME": "TOTAL TIME"},
            "Temperature needs the single explicit TOTAL TIME amplitude")
    flat = [number(value) for row in curve_rows for value in row]
    times, factors = tuple(flat[::2]), tuple(flat[1::2])
    require(len(times) == len(factors) >= 2 and times[0] == 0 and times[-1] >= end_time and
            all(left < right for left, right in zip(times, times[1:])),
            "Temperature amplitude must cover the step with ordered time/value pairs")
    return ThermalRamp(nodes, elements, end_time, initial_temperature, base, (times, factors),
                       step.get("NLGEOM", "NO") != "NO")


def check_frd_elements(path, elements):
    """Require the FRD long ASCII element block to match ordered C3D10 connectivity."""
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
                require(len(fields) == 5 and fields[0] == "-1" and fields[2] == "6",
                        "Expected a long ASCII FRD C3D10 element header")
                identifier = int(fields[1])
                entry = next(stream, "")
                require(entry.startswith(" -2") and len(entry.rstrip()) == 103,
                        "Expected a ten-node FRD element record")
                # The FRD node labels use adjacent ten-column integer fields.
                connectivity = tuple(int(entry[i:i+10]) for i in range(3, 103, 10))
                require(identifier not in checked and elements.get(identifier) == connectivity,
                        f"FRD element {identifier} differs from the executed deck")
                checked.add(identifier)
    raise ValueError("Missing or truncated FRD element block")


def audit(deck, sta, frd, *, temperature_unit, stress_unit):
    model = thermal_ramp(deck)
    check_frd_elements(frd, model.elements)
    accepted, retries = accepted_increments(sta, [model.end_time])
    steps = {(row["step"], row["increment"]): row for row in accepted}
    frames = {}
    last_key = accepted[-1]["step"], accepted[-1]["increment"]
    for key, time, field, values in frd_nonlinear_vectors(frd, model, {"NDTEMP", "STRESS"}):
        require(key in steps and isclose(time, steps[key]["total_time"], rel_tol=6e-6, abs_tol=1e-11),
                "FRD field has no time-matched accepted STA increment")
        frame = frames.setdefault(key, {})
        require(field not in frame, f"Duplicate {field} field for step {key[0]}, increment {key[1]}")
        component = {n: vector[0] for n, vector in values.items()}
        if field == "NDTEMP":
            exact_time = model.end_time if key == last_key else steps[key]["total_time"]
            expected = model.base_temperature * interpolate(model.amplitude, exact_time)
            lower, upper = min(component.values()), max(component.values())
            require(all(isclose(value, expected, rel_tol=6e-6, abs_tol=5e-8) for value in (lower, upper)),
                    f"FRD temperature disagrees with the executed amplitude at increment {key[1]}")
            frame[field] = {"minimum": lower, "maximum": upper, "from_deck": expected}
        else:
            minimum = min(component.values())
            tied = [node for node, value in component.items() if value == minimum]
            representative = min(tied)
            frame[field] = {"minimum": minimum, "maximum": max(component.values()),
                            "node_id_at_minimum": representative, "xyz_at_minimum": model.nodes[representative],
                            "nodes_tied_at_print_precision": len(tied)}
    require(frames.keys() == steps.keys() and all(frame.keys() == {"NDTEMP", "STRESS"} for frame in frames.values()),
            "Expected both NDTEMP and STRESS at every accepted increment")
    history = [{"step": key[0], "increment": key[1], "time_s": model.end_time if key == last_key else step["total_time"],
                "iterations": step["iterations"], "temperature": frames[key]["NDTEMP"], "signed_SX": frames[key]["STRESS"]}
               for key, step in steps.items()]
    return {
        "schema_version": 1,
        "component": "global SX", "field": "FRD nodal SXX", "stress_unit": stress_unit,
        "temperature_unit": temperature_unit, "coordinate_unit": "executed deck length unit",
        "nlgeom": model.nlgeom, "initial_temperature": model.initial_temperature,
        "amplitude_time_factor": [list(pair) for pair in zip(*model.amplitude)],
        "nodes": len(model.nodes), "C3D10_elements": len(model.elements),
        "accepted_increments": len(accepted), "unconverged_attempts": retries,
        "endpoint": history[-1], "history_minimum": min(history, key=lambda row: row["signed_SX"]["minimum"]),
        "history": history,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("deck", "sta", "frd", "output"):
        parser.add_argument(name, type=Path)
    for name in ("deck", "sta", "frd"):
        parser.add_argument(f"--expected-{name}-sha256")
    parser.add_argument("--temperature-unit", required=True, choices=("degF", "degC", "K"))
    parser.add_argument("--stress-unit", required=True, choices=("psi", "MPa", "Pa"))
    args = parser.parse_args()
    inputs = {name: getattr(args, name) for name in ("deck", "sta", "frd")}
    try:
        pins = {name: digest(path) for name, path in inputs.items()}
        for name, stamp in pins.items():
            expected = getattr(args, f"expected_{name}_sha256")
            require(expected is None or expected.lower() == stamp, f"{name} SHA-256 differs")
        report = audit(**inputs, temperature_unit=args.temperature_unit, stress_unit=args.stress_unit)
        require(all(digest(path) == pins[name] for name, path in inputs.items()), "An input changed during the audit")
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(dict(report, input_sha256=pins), stream, indent=2, allow_nan=False)
            stream.write("\n")
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
