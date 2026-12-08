"""CalculiX dead-force base-state and tangent checks for transferred solid modes."""

import math
import os
import struct
import subprocess

import numpy as np
from scipy import sparse

from ccx_static_evidence import frd_vectors
from modal_ccx import check_frd_geometry, digest, parse_spectrum, require
from modal_prestress import balance, eigen_residual, eigensystem, positive_factor, spectrum


def deck(model, count, matrix_only):
    output = ["*HEADING", "Reopened SOLIDWORKS Tet10 and Cartesian solid supports (m N kg s)",
              "*NODE,NSET=ALLNODES"]
    output.extend(",".join([str(i), *(f"{v:.12e}" for v in p)]) for i, p in enumerate(model.xyz, 1))
    output.append("*ELEMENT,TYPE=C3D10,ELSET=BODY")
    output.extend(",".join(map(str, (i, *(nodes+1)))) for i, nodes in enumerate(model.c3d10, 1))
    output += ["*MATERIAL,NAME=PART", "*ELASTIC", f"{model.E:.12g},{model.nu:.12g}",
               "*DENSITY", f"{model.density:.12g}", "*SOLID SECTION,ELSET=BODY,MATERIAL=PART", "*BOUNDARY"]
    output.extend(f"{node+1},{axis+1},{axis+1}" for node, axis in np.argwhere(model.fixed))
    loaded = bool(model.selections["forces"])
    if loaded:
        output += ["*STEP,NLGEOM", "*STATIC", "1.,1.,1e-5,1.",
                   "*CONTROLS,PARAMETERS=FIELD", "1e-8,1e-8,,,1e-8", "*CLOAD"]
        output.extend(f"{node+1},{axis+1},{model.load[node, axis]:.12e}" for node, axis in np.argwhere(model.load))
        if not matrix_only:
            output += ["*NODE PRINT,NSET=ALLNODES", "U,RF", "*EL PRINT,ELSET=BODY", "S"]
        output.append("*END STEP")
    output += ["*STEP,PERTURBATION" if loaded else "*STEP",
               "*FREQUENCY,SOLVER=MATRIXSTORAGE" if matrix_only else "*FREQUENCY,STORAGE=YES", str(count)]
    if not matrix_only:
        output += ["*NODE FILE,GLOBAL=YES", "U"]
    return "\n".join(output + ["*END STEP"]) + "\n"


def run_deck(output, exe, source, stem):
    (output / f"{stem}.inp").write_text(source, encoding="ascii", newline="\n")
    env = os.environ | {"OMP_NUM_THREADS": "1", "CCX_NPROC_STIFFNESS": "1", "CCX_NPROC_EQUATION_SOLVER": "1"}
    p = subprocess.run([str(exe), "-i", stem], cwd=output, env=env, capture_output=True, timeout=600)
    (output / f"{stem}.stdout").write_bytes(p.stdout)
    (output / f"{stem}.stderr").write_bytes(p.stderr)
    require(p.returncode == 0 and b"*ERROR" not in p.stdout.upper() and b"JOB FINISHED" in p.stdout.upper(),
            f"CalculiX job {stem} failed. See solver logs.")
    return p.stdout


def read_matrix(path, n):
    packed = np.loadtxt(path, ndmin=2)
    require(packed.shape[1] == 3 and np.isfinite(packed).all(), "Invalid printed matrix triplets.")
    coordinates = packed[:, :2].astype(int)
    require(np.array_equal(packed[:, :2], coordinates) and np.all((coordinates >= 1) & (coordinates <= n)) and
            np.all(coordinates[:, 0] <= coordinates[:, 1]), "Invalid matrix upper triangle.")
    i, j = (coordinates-1).T
    upper = sparse.coo_matrix((packed[:, 2], (i, j)), shape=(n, n)).tocsr()
    require(upper.nnz == len(i) and np.count_nonzero(i == j) == n, "Incomplete or repeated matrix entries.")
    return upper + upper.T - sparse.diags(upper.diagonal(), format="csr")


def ccx_modes(model, output, free, count, loaded):
    frd = output / "modal.frd"
    check_frd_geometry(output/"modal.inp", frd)
    published = parse_spectrum(output / "modal.dat")
    binary = (output / "modal.eig").read_bytes()
    # Symmetric noncyclic CCX 2.23 storage: prestress adds 4 doubles per node, vectors are mode-major at EOF.
    offset = 12 + (32*len(model.ids) if loaded else 0)
    vector_offset = len(binary) - 8*len(free)*count
    require(vector_offset > offset+4+8*count and struct.unpack_from("<3i", binary) == (0, 1, int(loaded))
            and struct.unpack_from("<i", binary, offset) == (count,) and len(published) == count,
            "Unexpected CalculiX 2.23 eigenfile layout.")
    values = np.frombuffer(binary, dtype="<f8", offset=offset+4, count=count)
    modes = np.frombuffer(binary, dtype="<f8", offset=vector_offset).reshape(count, len(free)).T
    require(np.all(values > 0) and np.all(np.diff(values) >= 0) and np.isfinite(modes).all() and
            np.allclose(values, [m["eigenvalue_rad2_s2"] for m in published], rtol=6e-7),
            "Stored eigenvalues differ from the CalculiX table.")
    fields = {}
    mode = None
    with frd.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("    1PMODE"):
                mode = int(line.split()[-1])
            elif line.startswith(" -4  DISP") and mode is not None:
                vectors, labels = frd_vectors(stream)
                require(mode not in fields and set(vectors) == set(range(1, len(model.ids)+1)) and
                        labels[:3] == ["D1", "D2", "D3"], "Inconsistent modal node or displacement labels.")
                fields[mode] = np.array([vectors[i] for i in range(1, len(model.ids)+1)], float).ravel()
    require(set(fields) == set(range(1, count+1)), "Incomplete CalculiX FRD mode blocks.")
    exact = np.zeros((model.xyz.size, count))
    exact[free] = modes
    frd_values = np.column_stack([fields[i] for i in range(1, count+1)])
    field_diff = np.linalg.norm(exact-frd_values, axis=0)/np.linalg.norm(exact, axis=0)
    require(np.max(field_diff) <= 6e-6, "Double precision eigenvectors differ from the printed FRD fields.")
    return values, modes, exact, field_diff


def static_rows(text, marker, count, width):
    require(marker in text, f"Missing static printout: {marker}.")
    rows = text.split(marker, 1)[1].splitlines()[2:count+2]
    values = np.array([row.split() for row in rows], float)
    require(values.shape == (count, width) and np.isfinite(values).all(), f"Incomplete static printout: {marker}.")
    return values


def ccx_static(model, output):
    table = (output / "modal.dat").read_text(encoding="ascii").split("E I G E N V A L U E", 1)[0]
    n, m = len(model.ids), len(model.element_ids)
    u = static_rows(table, " displacements (vx,vy,vz)", n, 4)
    rf = static_rows(table, " forces (fx,fy,fz)", n, 4)
    stress = static_rows(table, " stresses (elem, integ.pnt.", 4*m, 8).reshape(m, 4, 8)
    require(np.array_equal(u[:, 0], np.arange(1, n+1)) and np.array_equal(rf[:, 0], u[:, 0]) and
            np.all(stress[:, :, 0] == np.arange(1, m+1)[:, None]) and np.all(stress[:, :, 1] == [1, 2, 3, 4]),
            "Static fields do not cover the transferred mesh in deck order.")
    deformed = model.xyz + u[:, 1:]
    evidence = balance(model, deformed, rf[:, 1:], tolerance=1e-5)
    require(np.max(abs(u[:, 1:][model.fixed])) < 1e-12, "Static field violates fixed displacements.")
    history, matrix_history = [(output / f"{stem}.sta").read_text(encoding="ascii").splitlines()[2:]
                               for stem in ("modal", "tangent")]
    require(history and history == matrix_history and math.isclose(float(history[-1].split()[5]), 1),
            "The modal and matrix decks do not have the same converged static history.")
    stresses = np.average(stress[:, :, 2:].mean(axis=1), axis=0, weights=model.volume)
    evidence.update(reference_volume_weighted_mean_stress_Pa=dict(zip(
        ("Sxx", "Syy", "Szz", "Sxy", "Sxz", "Syz"), stresses.tolist())),
        max_abs_displacement_m=abs(u[:, 1:]).max(axis=0).tolist(), last_static_increment=history[-1].split())
    return evidence


def solve_ccx(model, output, exe, sha256, count):
    exe = exe.resolve()
    require(digest(exe) == sha256.lower(), "CalculiX executable hash differs.")
    loaded = bool(model.selections["forces"])
    prompt = run_deck(output, exe, deck(model, count, False), "modal")
    require(b"VERSION 2.23" in prompt.upper(), "The matrix/eigenfile verifier supports CalculiX 2.23.")
    matrix_log = run_deck(output, exe, deck(model, count, True), "tangent")
    require(not loaded or all(b"PERTURBATION PARAMETER IS ACTIVE" in log.upper()
                              for log in (prompt, matrix_log)), "The preloaded perturbation was not active.")
    ordered = np.array([tuple(map(int, row.split("."))) for row in
                        (output / "tangent.dof").read_text(encoding="ascii").splitlines()])
    require(ordered.ndim == 2 and ordered.shape[1] == 2 and np.all((ordered[:, 0] >= 1) &
            (ordered[:, 0] <= len(model.ids))) and np.isin(ordered[:, 1], [1, 2, 3]).all(), "Invalid DOF map.")
    free = 3*(ordered[:, 0]-1) + ordered[:, 1]-1
    require(np.array_equal(np.sort(free), np.flatnonzero(~model.fixed.ravel())),
            "Tangent DOFs differ from the transferred fixture.")
    K, M = [read_matrix(output / f"tangent.{ext}", len(free)) for ext in ("sti", "mas")]
    values, vectors, full, field_diff = ccx_modes(model, output, free, count, loaded)
    res = eigen_residual(K, M, values, vectors)
    factor, proof = positive_factor(K)
    independently, _ = eigensystem(K, M, count, factor)
    lambda_error = abs(independently/values-1)
    orthogonality = float(np.max(abs(vectors.T @ (M@vectors) - np.eye(count))))
    require(max(res) <= 1e-6 and max(lambda_error) <= 5e-7 and orthogonality <= 1e-6,
            "The eigenpairs do not verify against the separate CalculiX tangent, mass and DOF map.")
    static = ccx_static(model, output) if loaded else None
    np.savez_compressed(output / "ccx-modes.npz", ids=model.ids, xyz_m=model.xyz, modes=full)
    files = ("modal.inp", "modal.stdout", "modal.stderr", "modal.dat", "modal.frd", "modal.eig", "modal.sta",
             "tangent.inp", "tangent.stdout", "tangent.stderr", "tangent.sti", "tangent.mas", "tangent.dof",
             "tangent.sta", "ccx-modes.npz")
    return {"method": "CalculiX 2.23 nonlinear elastic dead-force base plus perturbation" if loaded else
                      "CalculiX 2.23 unloaded frequency extraction",
            "solver_sha256": sha256.lower(), "static": static, "positive_tangent": proof,
            "relative_eigenvalue_replay_difference": lambda_error.tolist(), "modal_mass_orthogonality_error": orthogonality,
            "FRD_relative_difference": field_diff.tolist(), "spectrum": spectrum(M, free, values, vectors, res),
            "artifacts": {name: digest(output/name) for name in files}}
