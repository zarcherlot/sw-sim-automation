"""Prepare a centered continuum wedge model from a verified, smooth Tri6 patch."""
import argparse
import csv
import json
from pathlib import Path

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

from ccx_static_evidence import FORCE_TO_N, LENGTH_TO_MM, digest, format_ccx_real, require, resultant
from composite_s6 import exterior_edges
from modal_ccx import ordered_elements


def table(path, columns, convert):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        require(rows.fieldnames == ["id", *columns], f"Unexpected columns in {path.name}")
        values = {}
        for row in rows:
            node = int(row["id"])
            require(node > 0 and node not in values, f"Invalid or repeated ID in {path.name}: {node}")
            values[node] = [convert(row[c]) for c in columns]
    require(values and np.isfinite(list(values.values())).all(), f"Empty or nonfinite table: {path.name}")
    return values


def wedge_shape(r, s, height):
    bary = np.asarray([1-r-s, r, s])
    edges = bary * bary[[1, 2, 0]]
    return np.concatenate((
        (1-height)*bary*(2*bary-2-height)/2, (1+height)*bary*(2*bary-2+height)/2,
        2*(1-height)*edges, 2*(1+height)*edges, (1-height**2)*bary
    ))


def wedge_jacobians(xyz, conn):
    """Sample determinants at three in-plane by three thickness Gauss points."""
    directions = np.eye(3)*1e-30j
    gradients = np.stack([
        np.column_stack([wedge_shape(*(np.array([r, s, h])+d)).imag/1e-30 for d in directions])
        for r, s in ((1/6, 1/6), (2/3, 1/6), (1/6, 2/3)) for h in (-np.sqrt(3/5), 0, np.sqrt(3/5))
    ])
    return np.linalg.det(np.einsum("eia,qib->eqab", xyz[conn], gradients))


def mirror_edges(mirrors, xyz, normals, boundary, index, tolerance, normal_tolerance):
    support = {}
    snapped = xyz.copy()
    for plane in mirrors:
        require(plane["axis"] in ("X", "Y", "Z"), "Mirror axis must be X, Y or Z")
        axis = "XYZ".index(plane["axis"])
        require(axis not in support, "Expected at most one mirror plane for each global axis")
        coordinate = float(plane["coordinate"])
        nodes = [index[node] for node in plane["edge_nodes"]]
        ids = np.unique(nodes)
        selected = boundary[np.isin(boundary, ids).all(axis=1)]
        require(len(ids) == len(nodes) and len(selected) and np.array_equal(np.unique(selected), ids),
                "Mirror selection must be a union of complete exterior Tri6 edges")
        distances = xyz[:, axis] - coordinate
        side = 1 if distances.mean() > 0 else -1
        require(np.isfinite(coordinate) and np.max(np.abs(distances[ids])) <= tolerance and
                np.min(side*distances) >= -tolerance and np.max(side*distances) > tolerance,
                "Mirror must match the selected exterior edges and lie on one side of the model")
        require(np.max(np.abs(normals[ids, axis])) <= normal_tolerance,
                "Shell director crosses the mirror plane")
        snapped[ids, axis] = coordinate
        support[axis] = ids, coordinate, side
    normals = normals.copy()
    for axis, (ids, _, _) in support.items():
        normals[ids, axis] = 0
    normal_lengths = np.linalg.norm(normals, axis=1, keepdims=True)
    require(np.min(normal_lengths) > 0, "Mirror planes eliminated a shell director")
    return snapped, normals/normal_lengths, support


def check_rigid_modes(xyz, fixed):
    scale = np.max(np.ptp(xyz, axis=0))
    relative = (xyz-xyz.mean(axis=0))/scale
    basis = np.eye(3)
    rows = np.asarray([np.r_[basis[dof-1], np.cross(relative[node-1], basis[dof-1])]
                       for node, dof in fixed])
    require(rows.ndim == 2 and np.linalg.matrix_rank(rows) == 6,
            "Transferred supports leave a rigid translation or rotation")


def transfer(nodes, elements, directors, spec):
    """Return the numerical wedge model in the declared consistent units."""
    unit = spec["length_unit"]
    factor = 1000/LENGTH_TO_MM[unit]
    thickness, tolerance = float(spec["thickness"]), float(spec["geometry_tolerance"])
    normal_tolerance = float(spec.get("director_normal_tolerance", 1e-6))
    require(np.isfinite([thickness, tolerance, normal_tolerance]).all() and 0 < tolerance < thickness and
            0 < normal_tolerance <= 1e-3, "Invalid thickness or geometry/director tolerances")
    native_ids = sorted(nodes)
    index = {node: i for i, node in enumerate(native_ids)}
    require(set(directors) == set(native_ids), "Directors must cover the entire native node table")
    points = {n: factor*np.asarray(nodes[n]) for n in native_ids}
    xyz = np.asarray(list(points.values()))
    normal = np.asarray([directors[n] for n in native_ids], dtype=float)
    length = np.linalg.norm(normal, axis=1, keepdims=True)
    require(np.isfinite(length).all() and np.min(length) > 0, "Invalid shell director")
    normal /= length
    ordered = ordered_elements(points, [[eid, *elements[eid]] for eid in sorted(elements)], "shell", True)
    tri = np.asarray([[index[n] for n in nodes] for _, nodes in ordered])
    require(np.array_equal(np.unique(tri), np.arange(len(xyz))), "The shell mesh contains unused nodes")
    boundary = exterior_edges(tri)
    corners = np.unique(tri[:, :3])
    require(not np.any(np.isin(tri[:, 3:], corners)), "Corner and edge-midside roles overlap")
    a, b = np.concatenate([tri[:, [0, 1]], tri[:, [1, 2]], tri[:, [2, 0]]]).T
    graph = coo_matrix((np.ones(len(a)), (a, b)), shape=(len(xyz), len(xyz))).tocsr()[corners][:, corners]
    require(connected_components(graph, directed=False, return_labels=False) == 1, "Expected one connected shell patch")
    middle, normal, support = mirror_edges(spec["mirrors"], xyz, normal, boundary, index, tolerance, normal_tolerance)
    offset = thickness*normal/2
    prism_xyz = np.vstack((middle-offset, middle+offset, middle[corners]))
    n = len(xyz)
    center = {node: 2*n+i for i, node in enumerate(corners)}

    first, second, third = middle[tri[:, :3]].transpose(1, 0, 2)
    orientation = np.einsum("ij,ij->i", np.cross(second-first, third-first), normal[tri[:, :3]].mean(axis=1))
    flip = orientation < 0
    tri[flip] = tri[flip][:, [0, 2, 1, 5, 4, 3]]
    mid_ids = np.asarray([[center[j] for j in row] for row in tri[:, :3]])
    conn = np.hstack((tri[:, :3], tri[:, :3]+n, tri[:, 3:], tri[:, 3:]+n, mid_ids))
    jac = wedge_jacobians(prism_xyz, conn)
    require(np.isfinite(jac).all() and np.min(jac) > 0, "Wedge has nonpositive sampled Jacobian")

    fixed = set()
    mirrors = []
    for axis, (nodes_on_plane, coordinate, side) in support.items():
        members = np.r_[nodes_on_plane, nodes_on_plane+n, [center[j] for j in nodes_on_plane if j in center]]+1
        require(np.min(side*(prism_xyz[:, axis]-coordinate)) >= -tolerance,
                "Extruded shell crosses a mirror plane")
        fixed.update((int(j), axis+1) for j in members)
        mirrors.append({"axis": "XYZ"[axis], "coordinate": coordinate,
                        "native_nodes": [native_ids[j] for j in nodes_on_plane], "wedge_nodes": members.tolist()})
    for restraint in spec["point_restraints"]:
        j = index[restraint["node"]]
        dofs = restraint["dofs"]
        require(j in center and dofs and all(type(dof) is int and dof in (1, 2, 3) for dof in dofs),
                "Point restraints require a native corner and global translational DOFs")
        fixed.update((center[j]+1, dof) for dof in dofs)
    check_rigid_modes(prism_xyz, fixed)

    applied = {}
    load_nodes = {}
    for load in spec["point_loads"]:
        native = load["node"]
        j = index[native]
        force = np.asarray(load["force"], dtype=float)
        require(j in center and native not in load_nodes and force.shape == (3,) and
                np.isfinite(force).all() and np.any(force != 0), "Expected unique nonzero loads at native corners")
        node = center[j]+1
        load_nodes[native] = node
        applied.update({(node, d): float(value) for d, value in enumerate(force, 1) if value != 0})
    require(applied and set(applied).isdisjoint(fixed), "A load component is missing or acts on a fixed DOF")
    xyz_by_id = dict(enumerate(prism_xyz, 1))
    force, moment = resultant(xyz_by_id, applied)
    metadata = {
        "native_nodes": len(xyz), "wedge_nodes": len(prism_xyz), "wedges": len(conn),
        "reoriented_triangles": int(flip.sum()),
        "max_mirror_snap": float(np.max(np.linalg.norm(middle-xyz, axis=1))),
        "min_sampled_jacobian": float(np.min(jac)),
        "mirrors": mirrors, "native_corner_to_middle_node": {native_ids[j]: i+1 for j, i in center.items()},
        "load_node_map": load_nodes, "load_resultant": force, "load_moment_about_origin": moment,
        "fixed_dof_count": len(fixed),
    }
    return prism_xyz, conn+1, sorted(fixed), applied, metadata


def write_deck(path, xyz, conn, fixed, applied, spec):
    young, poisson = float(spec["young"]), float(spec["poisson"])
    dt, total, minimum, maximum = map(float, spec["increments"])
    require(np.isfinite([young, poisson, dt, total, minimum, maximum]).all() and
            young > 0 and -1 < poisson < .5, "Expected positive isotropic linear elasticity")
    require(0 < minimum <= dt <= maximum <= total, "Invalid automatic increments")
    lines = ["*HEADING", "Centered C3D15 continuum transfer from verified Tri6 shell mesh.", "*NODE,NSET=ALLNODES"]
    lines.extend(",".join((str(i), *(format_ccx_real(v) for v in point)))
                 for i, point in enumerate(xyz, 1))
    lines.append("*ELEMENT,TYPE=C3D15,ELSET=BODY")
    lines.extend(",".join(map(str, [int(eid), *row])) for eid, row in zip(spec["element_ids"], conn, strict=True))
    lines.extend(["*MATERIAL,NAME=ELASTIC", "*ELASTIC", f"{format_ccx_real(young)},{format_ccx_real(poisson)}",
                  "*SOLID SECTION,ELSET=BODY,MATERIAL=ELASTIC", "*BOUNDARY"])
    lines.extend(f"{node},{dof},{dof}" for node, dof in fixed)
    increments = ",".join(map(format_ccx_real, (dt, total, minimum, maximum)))
    lines.extend(["*STEP,NLGEOM,INC=1000", "*STATIC", increments, "*CLOAD"])
    lines.extend(f"{node},{dof},{format_ccx_real(value)}" for (node, dof), value in applied.items())
    lines.extend(["*NODE FILE,FREQUENCY=1", "U,RF", "*EL PRINT,ELSET=BODY,TOTALS=ONLY,FREQUENCY=1", "ELSE", "*END STEP"])
    with path.open("x", encoding="ascii", newline="\n") as stream:
        stream.write("\n".join(lines)+"\n")


def prepare(mesh, director_path, parameters, out):
    spec = json.loads(parameters.read_text(encoding="utf-8-sig"))
    require(spec["schema_version"] == 1 and spec["length_unit"] in LENGTH_TO_MM and spec["force_unit"] in FORCE_TO_N,
            "Expected schema 1 and a supported consistent length and force unit")
    inputs = {"nodes": mesh/"nodes.csv", "elements": mesh/"elements.csv", "directors": director_path}
    for name, path in inputs.items():
        require(digest(path) == spec["input_sha256"][name], f"Input SHA-256 mismatch: {name}")
    nodes = table(inputs["nodes"], ["x_m", "y_m", "z_m"], float)
    elements = table(inputs["elements"], [f"n{i}" for i in range(1, 7)], int)
    directors = table(director_path, ["dx", "dy", "dz"], float)
    xyz, conn, fixed, applied, metadata = transfer(nodes, elements, directors, spec)
    spec["element_ids"] = sorted(elements)
    for name, path in inputs.items():
        require(digest(path) == spec["input_sha256"][name], f"Input changed during preparation: {name}")
    out.mkdir(parents=True, exist_ok=False)
    deck = out/"wedge.inp"
    write_deck(deck, xyz, conn, fixed, applied, spec)
    metadata.update(schema="tri6-centered-continuum-transfer/1", length_unit=spec["length_unit"],
                    force_unit=spec["force_unit"], thickness=spec["thickness"], deck_sha256=digest(deck),
                    inputs={k: {"path": p.resolve().as_posix(), "sha256": digest(p)}
                            for k, p in {**inputs, "parameters": parameters}.items()})
    (out/"transfer.json").write_text(json.dumps(metadata, indent=2, allow_nan=False)+"\n", encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("mesh", "directors", "parameters", "output"):
        p.add_argument(name, type=Path)
    a = p.parse_args()
    try:
        prepare(a.mesh, a.directors, a.parameters, a.output)
    except (KeyError, TypeError, ValueError, OSError) as e:
        p.exit(2, f"{e}\n")


if __name__ == "__main__":
    main()
