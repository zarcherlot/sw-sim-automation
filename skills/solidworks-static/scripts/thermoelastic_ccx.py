"""Solve small-deformation thermoelasticity on a pinned SOLIDWORKS Tet10 thermal mesh."""

import argparse
from collections import defaultdict
import csv
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path
import subprocess

import numpy as np

from modal_ccx import check_frd_geometry, digest, ordered_elements, read, read_ascii_frd_fields, require, write


def keyed_rows(data, label, header, convert):
    with io.StringIO(data.decode("utf-8-sig"), newline="") as stream:
        reader = csv.reader(stream)
        require(next(reader, None) == header, f"Unexpected table columns in {label}.")
        result = {}
        for row in reader:
            require(len(row) == len(header), f"Incomplete row in {label}.")
            node = int(row[0])
            require(node > 0 and node not in result, f"Duplicate or invalid ID in {label}.")
            result[node] = convert(row[1:])
    require(bool(result), f"Empty table {label}.")
    return result


def pinned_bytes(path, expected, message):
    data = path.read_bytes()
    require(sha256(data).hexdigest() == expected, message)
    return data


def load_inputs(archive, request, temperature_path, source_report):
    mesh = json.loads(pinned_bytes(archive / "thermal-solid-mesh.json", request["mesh_manifest_sha256"],
                                   "Thermal mesh manifest differs from approval."))
    thermal = json.loads(pinned_bytes(source_report, request["temperature_receipt_sha256"],
                                      "Temperature receipt differs from approval."))
    require(thermal.get("schema_version") == 1 and
            thermal.get("method") == "independent isoparametric Tet10 steady conduction",
            "Expected a steady Tet10 conduction solve receipt.")
    temperature_hash = request["temperature_sha256"]
    require(thermal.get("output_sha256", {}).get("temperature") == temperature_hash,
            "Nodal temperature field differs from the steady thermal solve receipt.")
    inputs = thermal["input_sha256"]
    thermal_request_hash = request.get("thermal_request_sha256")
    require(isinstance(thermal_request_hash, str) and len(thermal_request_hash) == 64 and
            all(c in "0123456789abcdef" for c in thermal_request_hash) and inputs["request"] == thermal_request_hash,
            "The steady thermal conditions differ from the approved thermal request.")
    require(mesh["schema_version"] == 1 and mesh["representation"] == "Tet10", "Expected a pinned Tet10 thermal mesh.")
    for key in ("model", "cwr"):
        require(digest(Path(mesh[key])) == mesh[key + "_sha256"], f"Native thermal {key} differs from approval.")
    require(mesh["nodes_sha256"] == inputs["nodes"] and mesh["elements_sha256"] == inputs["elements"],
            "Temperature source uses a different native mesh.")
    nodes = pinned_bytes(archive / "nodes.csv", mesh["nodes_sha256"], "Native thermal node table differs.")
    elements = pinned_bytes(archive / "tet10.csv", mesh["elements_sha256"], "Native thermal element table differs.")
    field = pinned_bytes(temperature_path, temperature_hash, "Nodal temperature field differs from approval.")
    xyz = keyed_rows(nodes, "nodes.csv", ["id", "x_mm", "y_mm", "z_mm"],
                     lambda row: np.array(row, dtype=float) / 1000)
    topology = keyed_rows(elements, "tet10.csv", ["id"] + [f"n{i}" for i in range(1, 11)],
                          lambda row: [int(x) for x in row])
    temperatures = keyed_rows(field, temperature_path.name, ["id", "temperature_K"], lambda row: float(row[0]))
    require(xyz.keys() == temperatures.keys() and len(xyz) == mesh["NodeCount"] and
            len(topology) == mesh["ElementCount"] and
            thermal["node_count"] == len(xyz) and thermal["element_count"] == len(topology),
            "Temperature field or topology is incomplete.")
    require(np.isfinite(list(xyz.values())).all() and all(math.isfinite(t) and t >= 0 for t in temperatures.values()),
            "Invalid model position or Kelvin temperature.")
    cells = ordered_elements(xyz, [[eid, *nodes] for eid, nodes in topology.items()], "solid", True)
    require({node for _, nodes in cells for node in nodes} == set(xyz), "An exported native node has no structural element.")
    return mesh, xyz, cells, temperatures


def fixture_dofs(mesh, xyz, requested):
    directions = {"X": 1, "Y": 2, "Z": 3}
    fixtures = {}
    for item in requested:
        index, axes = item["face_index"], item["directions"]
        require(type(index) is int and 0 <= index < len(mesh["boundaries"]) and
                isinstance(axes, list) and axes and len(set(axes)) == len(axes) and set(axes) <= directions.keys(),
                "A fixture must specify a saved face index and distinct global directions.")
        face = mesh["boundaries"][index]
        require(face["face"]["surface"] == "plane", "This transfer supports global Cartesian restraints on planar faces.")
        nodes = set(face["native_node_ids"])
        require(nodes and nodes <= xyz.keys(), "A fixture has incomplete mesh selection.")
        fixtures.setdefault(index, set()).update((node, directions[axis]) for node in nodes for axis in axes)
    fixed = sorted(set().union(*fixtures.values()))
    center = np.mean(list(xyz.values()), axis=0)
    identity = np.eye(3)
    rigid = [np.r_[identity[dof - 1], np.cross(identity[dof - 1], xyz[node] - center)] for node, dof in fixed]
    require(rigid and np.linalg.matrix_rank(rigid) == 6, "A rigid-body motion remains in the specified fixture set.")
    return fixtures, fixed


def support_reactions(fixtures, reactions):
    owners = defaultdict(list)
    for face_index in sorted(fixtures):
        for dof in fixtures[face_index]:
            owners[dof].append(face_index)

    forces = defaultdict(lambda: np.zeros(3))
    counts = defaultdict(int)
    for (node, direction), faces in sorted(owners.items()):
        key = tuple(faces)
        forces[key][direction - 1] += reactions[node][direction - 1]
        counts[key] += 1

    support = []
    for face_index, dofs in fixtures.items():
        key = (face_index,)
        axes = {direction for _, direction in dofs}
        support.append(dict(face_index=face_index, directions=["XYZ"[axis - 1] for axis in sorted(axes)],
                            nodes=len({node for node, _ in dofs}), force_N=forces[key].tolist(),
                            exclusive_DOFs=counts[key], shared_DOFs=len(dofs) - counts[key]))
    shared = [dict(face_indices=list(faces), DOFs=counts[faces], force_N=forces[faces].tolist())
              for faces in sorted(counts) if len(faces) > 1]
    return support, shared


def build_deck(xyz, cells, temperatures, fixed, request, path):
    young, poisson = float(request["young_Pa"]), float(request["poisson"])
    alpha, zero = float(request["expansion_per_K"]), float(request["zero_strain_temperature_K"])
    require(all(math.isfinite(v) for v in (young, poisson, alpha, zero)) and young > 0 and -1 < poisson < .5 and zero >= 0,
            "Invalid isotropic material or reference temperature.")
    with path.open("x", encoding="ascii", newline="\n") as deck:
        deck.write("*HEADING\nThermoelastic transfer on archived Tet10 mesh, SI\n*NODE,NSET=NALL\n")
        for node, position in xyz.items():
            deck.write(f"{node}," + ",".join(f"{value:.12e}" for value in position) + "\n")
        deck.write("*ELEMENT,TYPE=C3D10,ELSET=EALL\n")
        for eid, nodes in cells:
            deck.write(",".join(map(str, [eid, *nodes])) + "\n")
        deck.write(f"*MATERIAL,NAME=BODY\n*ELASTIC\n{young:.12e},{poisson:.12e}\n"
                   f"*EXPANSION,ZERO={zero:.12e}\n{alpha:.12e}\n*SOLID SECTION,ELSET=EALL,MATERIAL=BODY\n"
                   f"*INITIAL CONDITIONS,TYPE=TEMPERATURE\nNALL,{zero:.12e}\n*BOUNDARY\n")
        for node, dof in fixed:
            deck.write(f"{node},{dof},{dof},0\n")
        deck.write("*STEP\n*STATIC\n*TEMPERATURE\n")
        for node, temp in temperatures.items():
            deck.write(f"{node},{temp:.12e}\n")
        deck.write("*NODE FILE\nU,RF,NT\n*EL FILE\nS\n*END STEP\n")


def solve(archive, temperature, source_report, request_path, output, executable, solver_sha256):
    request = read(request_path)
    require(digest(executable) == solver_sha256, "CalculiX executable differs from approval.")
    mesh, xyz, cells, temps = load_inputs(archive, request, temperature, source_report)
    fixtures, fixed = fixture_dofs(mesh, xyz, request["fixtures"])
    output.mkdir()
    deck = output / "transfer.inp"
    build_deck(xyz, cells, temps, fixed, request, deck)
    process = subprocess.run([str(executable), "-i", deck.stem], cwd=output, capture_output=True,
                             env=os.environ | {"OMP_NUM_THREADS": "2"}, timeout=240, check=False)
    (output / "solver.stdout").write_bytes(process.stdout)
    (output / "solver.stderr").write_bytes(process.stderr)
    require(process.returncode == 0 and b"*ERROR" not in process.stdout.upper(), "CalculiX thermal stress solve failed.")
    frd = deck.with_suffix(".frd")
    geometry = check_frd_geometry(deck, frd)
    fields = {name: vectors for _, name, vectors in read_ascii_frd_fields(
        frd, {"DISP": 3, "STRESS": 6, "FORC": 3, "NDTEMP": 1})}
    require(set(fields) == {"DISP", "STRESS", "FORC", "NDTEMP"} and
            all(rows.keys() == xyz.keys() for rows in fields.values()), "Missing full CalculiX output fields.")
    require(all(np.isfinite(list(rows.values())).all() for rows in fields.values()), "Nonfinite CalculiX fields.")
    temperature_error = max(abs(fields["NDTEMP"][node][0] - value) for node, value in temps.items())
    require(temperature_error <= max(1e-4, max(temps.values()) * 5e-6), "Structural solve used a different temperature field.")
    reactions = {node: np.array(value) for node, value in fields["FORC"].items()}
    support, shared = support_reactions(fixtures, reactions)
    force = np.sum(list(reactions.values()), axis=0)
    moment = np.sum([np.cross(xyz[node], reaction) for node, reaction in reactions.items()], axis=0)
    displacement = np.array(list(fields["DISP"].values())) * 1000
    stress = np.array(list(fields["STRESS"].values())) / 1e6
    report = dict(schema_version=1, method="CalculiX static thermoelasticity, identical native Tet10 nodes",
                  native_model_sha256=mesh["model_sha256"], native_cwr_sha256=mesh["cwr_sha256"],
                  mesh_manifest_sha256=request["mesh_manifest_sha256"], temperature_source=str(source_report),
                  temperature_receipt_sha256=request["temperature_receipt_sha256"],
                  thermal_request_sha256=request["thermal_request_sha256"], temperature_sha256=request["temperature_sha256"],
                  solver=str(executable), solver_sha256=solver_sha256, solver_code=process.returncode,
                  deck_sha256=digest(deck), frd_sha256=digest(frd), geometry=geometry, supporting_faces=support,
                  shared_support_reactions=shared,
                  max_imported_temperature_error_K=temperature_error, min_temperature_K=min(temps.values()),
                  max_temperature_K=max(temps.values()), fixed_DOFs=len(fixed),
                  displacement_mm_min=displacement.min(axis=0).tolist(), displacement_mm_max=displacement.max(axis=0).tolist(),
                  stress_MPa_min=stress.min(axis=0).tolist(), stress_MPa_max=stress.max(axis=0).tolist(),
                  stress_component_order=["SX", "SY", "SZ", "TXY", "TYZ", "TZX"],
                  net_reaction_N=force.tolist(), net_reaction_moment_Nm=moment.tolist())
    write(output / "transfer.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("archive", "temperature", "source_report", "request", "output", "ccx"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--ccx-sha256", required=True)
    args = parser.parse_args()
    solve(args.archive.resolve(), args.temperature.resolve(), args.source_report.resolve(), args.request.resolve(),
          args.output.resolve(), args.ccx.resolve(), args.ccx_sha256)
