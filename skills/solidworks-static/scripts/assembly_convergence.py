"""Check separate regional stress and displacement convergence on verified assembly archives."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import subprocess

import numpy as np
from scipy.spatial import cKDTree


MEASURES = {"stress": ("nodal_von_mises_max", "MPa"), "displacement": ("nodal_resultant_max", "mm")}
TOOL = Path(__file__).with_name("sw-static.ps1")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _unique(pairs):
    row = dict(pairs)
    require(len(row) == len(pairs), "Duplicate JSON field")
    return row


def _json(raw):
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _fingerprint(row):
    return _digest(json.dumps(row, sort_keys=True, allow_nan=False, separators=(",", ":")).encode())


def _pinned(path, expected):
    data = Path(path).read_bytes()
    require(isinstance(expected, str) and _digest(data) == expected.lower(), f"SHA-256 mismatch for {path}")
    return data


def _fields(obj, keys, label):
    require(isinstance(obj, dict) and set(obj) == set(keys.split()), f"Expected {label} fields {keys}")


def _numeric(value):
    return type(value) in (float, int) and math.isfinite(value)


def _validate(plan):
    _fields(plan, "schema frame region stress displacement mesh_scales levels", "plan")
    require(plan["schema"] == "assembly-convergence-v1" and plan["frame"] == "model_global",
            "Expected assembly-convergence-v1 in model_global coordinates")
    region = plan["region"]
    require(isinstance(region, dict) and set(region) in ({"min_mm", "max_mm"}, {"face_group"},
            {"min_mm", "max_mm", "face_group"}), "Specify a fixed mm box, an approved face group, or both")
    if "min_mm" in region:
        for key in ("min_mm", "max_mm"):
            v = region[key]
            require(isinstance(v, list) and len(v) == 3 and all(map(_numeric, v)), "Invalid region in mm")
        require(all(a < b for a, b in zip(region["min_mm"], region["max_mm"])), "Invalid regional bounds")
    if "face_group" in region:
        face = region["face_group"]
        _fields(face, "item selection_index component", "face group")
        require(all(isinstance(face[k], str) and face[k].strip() for k in ("item", "component")) and
                type(face["selection_index"]) is int and face["selection_index"] >= 0, "Invalid face group")
    for name, (measure, unit) in MEASURES.items():
        gate = plan[name]
        _fields(gate, "measure unit max_relative_change max_drift_mm", name)
        require((gate["measure"], gate["unit"]) == (measure, unit), f"Unsupported {name} measure or unit")
        change, drift = gate["max_relative_change"], gate["max_drift_mm"]
        require(_numeric(change) and 0 <= change < 1 and _numeric(drift) and drift >= 0,
                f"Invalid {name} convergence thresholds")
    scales = plan["mesh_scales"]
    require(isinstance(scales, list) and all(_numeric(s) and s > 0 for s in scales)
            and all(a > b for a, b in zip(scales, scales[1:])), "Expected decreasing positive mesh scales")
    require(isinstance(plan["levels"], list) and len(scales) == len(plan["levels"]),
            "Missing level entries for requested mesh scales")


def _archive(level):
    _fields(level, "manifest manifest_sha256 approved_request request_sha256", "level")
    for key in ("manifest", "approved_request"):
        require(isinstance(level[key], str) and Path(level[key]).is_absolute(), f"Expected absolute {key} path")
    manifest = Path(level["manifest"])
    require(manifest.name == "assembly-static-manifest.json", "Expected assembly-static-manifest.json")
    inventory = _json(_pinned(manifest, level["manifest_sha256"]))
    request = _json(_pinned(level["approved_request"], level["request_sha256"]))
    check = subprocess.run(["pwsh", "-NoProfile", "-File", TOOL, "-Action", "verify",
                            "-InputFile", manifest, "-ExpectedSha256", level["manifest_sha256"],
                            "-InputsFile", level["approved_request"], "-RunDirectory", manifest.parent],
                           capture_output=True, timeout=240)
    require(check.returncode == 0, "Native archive verification failed: " +
            (check.stderr or check.stdout).decode("utf-8", "replace")[-800:])
    lines = check.stdout.decode("utf-8-sig").splitlines()
    receipt = _json(lines[-1].encode()) if lines else {}
    require(receipt.get("ok") is True and receipt.get("schema") == inventory["schema"],
            "Invalid verification receipt")
    files = {x["path"]: x["sha256"] for x in inventory["files"]}
    require(files["request.json"].lower() == level["request_sha256"].lower(),
            "Approved request does not match the manifest")

    def read(name):
        return _pinned(manifest.parent/name, files[name])

    return request, receipt, read


def _table(raw, header):
    # The native verifier already enforces unique positive IDs, units, counts and finite
    # fields. Explicitly join by ID here too, never by row number.
    lines = raw.splitlines()
    require(lines and lines[0].decode("utf-8-sig") == header, f"Unexpected units for {header}")
    rows = np.loadtxt(lines[1:], delimiter=",", ndmin=2)
    require(rows.shape[1] == len(header.split(",")) and np.isfinite(rows).all(), "Invalid nodal field")
    rows = rows[rows[:, 0].argsort()]
    require(np.all(np.diff(rows[:, 0]) > 0), "Duplicate node")
    return rows[:, 0].astype(np.int64), rows[:, 1:]


def _regional_fields(read, region, n):
    ids, xyz = _table(read("reopened/nodes.csv"), "id,x_mm,y_mm,z_mm")
    uid, u = _table(read("reopened/displacements.csv"), "id,ux_mm,uy_mm,uz_mm")
    sid, v = _table(read("reopened/equivalent-stress.csv"), "id,von_MPa")
    require(len(ids) == n and np.array_equal(ids, uid) and np.array_equal(ids, sid), "Nodal ID sets differ")
    keep = np.ones(n, dtype=bool)
    if "min_mm" in region:
        keep &= ((xyz >= region["min_mm"]) & (xyz <= region["max_mm"])).all(axis=1)
    if "face_group" in region:
        groups = _json(read("reopened/face-node-groups.json"))["selection_node_sets"]
        selected = [g for g in groups if all(g[k] == v for k, v in region["face_group"].items())]
        require(len(selected) == 1, "Missing or ambiguous approved face group")
        keep &= np.isin(ids, selected[0]["ids"])
    ids, xyz = ids[keep], xyz[keep]
    require(len(ids) >= 3, "Insufficient regional nodes")
    readings = {"regional_nodes": len(ids)}
    for name, values in (("stress", v[keep, 0]), ("displacement", np.linalg.norm(u[keep], axis=1))):
        peak = float(values.max())
        require(math.isfinite(peak) and peak >= 0, "Invalid regional peak")
        ties = values == peak
        readings[name] = dict(value=peak, unit=MEASURES[name][1], nodes=ids[ties].tolist(),
                              xyz_mm=xyz[ties].tolist())
    return readings


def _read_level(level, scale, region):
    request, receipt, read = _archive(level)
    mesh = _json(read("mesh.json"))
    solver = _json(read("solver.json"))
    require(mesh["scale"] == request["mesh_scale"] == scale, "Unexpected or missing mesh scale")
    require(_numeric(mesh["size_m"]) and mesh["size_m"] > 0, "Invalid measured mesh size")
    result = _json(read("reopened/result.json"))
    require(result["frame"] == "model_global" and result["result_step"] == 1 and
            receipt["cwr_sha256"] == result["cwr_sha256"], "Different step, frame or CWR")
    definition = _json(read("definition-work.json"))["definition"]
    # For a newly created study the name labels one solve. Saved studies must
    # retain the original name. All remaining inputs and native settings must match.
    study = request["study"]
    del request["mesh_scale"]
    if "create" in request:
        del request["study"], definition["study"]
    identity = dict(request=_fingerprint(request), definition=_fingerprint(definition),
                    mesh_basis=_fingerprint(_json(read("mesh-basis.json"))),
                    mesher=mesh["mesher"], quality=mesh["quality"],
                    sw_version=solver["sw_version"], simulation_version=solver["simulation_version"])
    return dict(study=study, mesh_scale=scale, size_mm=1000*mesh["size_m"], nodes=mesh["nodes"],
                elements=mesh["elements"], cwr_sha256=receipt["cwr_sha256"], identity=identity,
                **_regional_fields(read, region, mesh["nodes"]))


def _drift(a, b):
    # Bidirectional nearest distance between *sets* of tied maxima. Mesh node IDs
    # and the exporter tie-breaking order have no cross-level meaning.
    def distance(p, q):
        return float(cKDTree(q).query(p)[0].max())
    return max(distance(a, b), distance(b, a))


def _metric(rows, name, limits, blocked):
    reasons, transitions = [], []
    if any(reason.startswith(("different_", "reused_", "no_refinement_")) for reason in blocked):
        return dict(converged=False, reasons=["incomparable_levels"], transitions=[])
    for i, row in enumerate(rows):
        if row[name]["value"] == 0:
            reasons.append(f"zero_response_at_{row['mesh_scale']}")
        if not i or row["level"] != rows[i-1]["level"]+1:
            continue
        previous = rows[i-1]
        a, b = previous[name]["value"], row[name]["value"]
        delta = abs(b-a)/a if a else None
        max_drift = max(_drift(earlier[name]["xyz_mm"], row[name]["xyz_mm"]) for earlier in rows[:i])
        transitions.append(dict(from_scale=previous["mesh_scale"], to_scale=row["mesh_scale"],
                                relative_change=delta, max_drift_from_prior_mm=max_drift))
        if delta is None or delta > limits["max_relative_change"]:
            reasons.append(f"change_at_{row['mesh_scale']}")
        if max_drift > limits["max_drift_mm"]:
            reasons.append(f"hotspot_drift_at_{row['mesh_scale']}")
    return dict(converged=not blocked and not reasons, reasons=reasons, transitions=transitions)


def evaluate(plan):
    _validate(plan)
    rows, reasons = [], []
    for i, (scale, level) in enumerate(zip(plan["mesh_scales"], plan["levels"]), 1):
        if level is None:
            reasons.append(f"missing_level_{scale}")
            continue
        row = _read_level(level, scale, plan["region"])
        row["level"] = i
        if rows:
            for key, value in row["identity"].items():
                if value != rows[0]["identity"][key]:
                    reasons.append(f"different_{key}_at_{scale}")
            if any(prev["cwr_sha256"] == row["cwr_sha256"] for prev in rows):
                reasons.append(f"reused_result_at_{scale}")
            if row["size_mm"] >= rows[-1]["size_mm"] or any(
                    row[k] <= rows[-1][k] for k in ("nodes", "elements", "regional_nodes")):
                reasons.append(f"no_refinement_at_{scale}")
        rows.append(row)
    if len(rows) < 3:
        reasons.append("need_at_least_three_levels")
    checks = {name: _metric(rows, name, plan[name], reasons) for name in MEASURES}
    return dict(scope="regional_mesh_convergence_only", plan=plan, levels=rows, reasons=reasons,
                **checks, converged=all(item["converged"] for item in checks.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = evaluate(_json(_pinned(args.plan, args.sha256)))
    except (ValueError, KeyError, TypeError, ArithmeticError, OSError, subprocess.SubprocessError) as error:
        result = dict(converged=False, reasons=[str(error)])
    result.update(plan_sha256=args.sha256, tool_sha256=_digest(Path(__file__).read_bytes()))
    message = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(message)
    print(json.dumps(dict(converged=result["converged"], reasons=result["reasons"], output=str(args.output),
                          checks={name: result[name]["reasons"] for name in MEASURES if name in result})))
    return 0 if result["converged"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
