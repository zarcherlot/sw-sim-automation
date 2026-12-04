"""Compare uniform shell thicknesses under one transverse gravity case.

The first thickness is refined. Additional thicknesses are measured on the same
final mesh setting and retain a separate convergence status.
"""
import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
from pathlib import Path


def write_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False),
                         encoding="utf-8")
    temporary.replace(path)


def fingerprint(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def relative_change(current, previous):
    return abs((current - previous) / current) if current else None


def actual_solver(logs):
    for path in sorted(logs.glob("*.OUT")):
        lines=path.read_text(encoding="utf-8",errors="replace").splitlines()
        for i,line in enumerate(lines):
            match=re.search(r"SOLVER TYPE ACTUALLY USED.*?\(FISOL\)\s*=\s*(\d+)",line,re.IGNORECASE)
            if not match:
                continue
            code=int(match.group(1))
            name=None
            for entry in lines[i+1:i+20]:
                legend=re.search(r"EQ\.\s*(\d+),\s*(.+?)\s*$",entry,re.IGNORECASE)
                if legend and int(legend.group(1))==code:
                    name=legend.group(2)
                    break
            return {"fisol":code,"name":name,"file":path.name}
    return None


def run_level(tool, root, base, thickness, size, index, wait_seconds):
    label = f"level-{index:02d}"
    request = root / (label + ".json")
    directory = root / label
    write_json(request, {**base, "thickness_mm": thickness, "mesh_mm": size})
    log = root / (label + ".log")
    with log.open("wb") as stream:
        run = subprocess.run(["pwsh", "-NoProfile", "-File", str(tool), "-Action", "shell-gravity",
                              "-InputFile", str(request), "-OutputDirectory", str(directory),
                              "-NativeWaitSeconds", str(wait_seconds)], stdout=stream,
                             stderr=subprocess.STDOUT, check=False)
    if run.returncode:
        raise RuntimeError(f"{label} exited {run.returncode}. Inspect {log.name} and its native output directory.")
    return read_level(directory, request, base["model_sha256"], thickness, size)


def read_level(directory, request, model_sha256, thickness, size):
    """Summarize a native archive after checking its request, model and result database."""
    label = directory.name
    document = directory / "shell-result.json"
    result = json.loads(document.read_text(encoding="utf-8-sig"))
    if result["input_model_sha256"].lower() != model_sha256.lower() or result["request_sha256"] != fingerprint(request):
        raise ValueError(f"{label} result does not match its request or approved model")
    if result["thickness_mm"] != thickness or result["mesh_mm"] != size:
        raise ValueError(f"{label} result has different thickness or mesh size")
    for filename, key in [("model", "model_sha256"), ("cwr", "cwr_sha256")]:
        target = Path(result[filename]).resolve(strict=True)
        if not target.is_relative_to(directory.resolve()) or fingerprint(target) != result[key]:
            raise ValueError(f"{label} {filename} fingerprint differs")
    measurement = result["reopened"]
    return {
        "evidence": f"{label}/shell-result.json", "evidence_sha256": fingerprint(document),
        "mesh_mm": size, "thickness_mm": thickness, "nodes": result["nodes"], "elements": result["elements"],
        "tip_along_gravity_mm": measurement["tip_along_gravity_mm"],
        "tip_node": measurement.get("tip_node"), "tip_xyz_m": measurement.get("tip_xyz_m"),
        "reaction_N": measurement["reaction_N"], "force_residual_ratio": result["force_residual_ratio"],
        "actual_solver": actual_solver(directory/"solver-logs"),
        "top_peak_xyz_m": measurement["top_von_MPa"]["xyz_m"] if result["top_stress_reopened"] else None,
        "bottom_peak_xyz_m": measurement["bottom_von_MPa"]["xyz_m"] if result["bottom_stress_reopened"] else None,
        "top_von_MPa": measurement["top_von_MPa"]["value"] if result["top_stress_reopened"] else None,
        "bottom_von_MPa": measurement["bottom_von_MPa"]["value"] if result["bottom_stress_reopened"] else None,
    }


def execute(spec_path, root, tool, wait_seconds):
    source = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    base = source.copy()
    sizes = base.pop("mesh_mm")
    thicknesses = base.pop("thickness_mm")
    mesh_tol = base.pop("mesh_rel_tol")
    balance_tol = base.pop("balance_rel_tol")
    stress_tol = base.pop("stress_rel_tol", None)
    if stress_tol is not None and (type(stress_tol) not in (float, int)
                                   or not math.isfinite(stress_tol) or stress_tol <= 0):
        raise ValueError("Stress tolerance must be a finite positive fraction")
    if not (isinstance(sizes, list) and len(sizes) >= 2 and isinstance(thicknesses, list) and thicknesses):
        raise ValueError("Specify at least two mesh sizes and one thickness")
    if not all(isinstance(v, (float, int)) and math.isfinite(v) and v > 0
               for v in [*sizes, *thicknesses, mesh_tol, balance_tol]):
        raise ValueError("Specify positive numerical sizes and tolerances")
    if any(b >= a for a, b in zip(sizes, sizes[1:])) or len(set(thicknesses)) != len(thicknesses):
        raise ValueError("Mesh sizes must strictly decrease and thickness values must be distinct")
    if fingerprint(Path(base["model"])) != base["model_sha256"].lower():
        raise ValueError("Approved source model fingerprint differs")
    root.mkdir(parents=True, exist_ok=False)
    write_json(root / "series-request.json", source)
    levels = []
    summary = {"status": "in_progress", "request_sha256": fingerprint(root / "series-request.json"),
               "mesh_rel_tol": mesh_tol, "balance_rel_tol": balance_tol,
               "primary_displacement_converged": False, "primary_requested_metrics_passed": False,
               "stress_rel_tol": stress_tol, "primary_stress_change_passed": None, "levels": levels}
    write_json(root / "summary.json", summary)
    try:
        for size in sizes:
            current = run_level(tool, root, base, thicknesses[0], size, len(levels)+1, wait_seconds)
            if levels:
                previous = levels[-1]
                if current.get("actual_solver") and previous.get("actual_solver"):
                    current["solver_changed_from_previous"] = current["actual_solver"]["fisol"] != previous["actual_solver"]["fisol"]
                for key in ("tip_along_gravity_mm", "top_von_MPa", "bottom_von_MPa"):
                    value = current[key]
                    current[key + "_relative_change"] = (relative_change(value, previous[key])
                                                          if value is not None and previous[key] is not None else None)
                if stress_tol is not None:
                    changes = []
                    for key in ("top_von_MPa", "bottom_von_MPa"):
                        delta = current[key + "_relative_change"]
                        if current[key] == 0 and previous[key] == 0:
                            delta = current[key + "_relative_change"] = 0.0
                        changes.append(delta)
                    summary["primary_stress_change_passed"] = all(d is not None and d <= stress_tol for d in changes)
                change = current["tip_along_gravity_mm_relative_change"]
                summary["primary_displacement_converged"] = (
                    current["nodes"] > previous["nodes"] and current["elements"] > previous["elements"]
                    and change is not None and change <= mesh_tol
                    and max(current["force_residual_ratio"], previous["force_residual_ratio"]) <= balance_tol)
            summary["primary_requested_metrics_passed"] = (summary["primary_displacement_converged"]
                    and (stress_tol is None or summary["primary_stress_change_passed"] is True))
            levels.append(current)
            write_json(root / "summary.json", summary)
            if summary["primary_requested_metrics_passed"]:
                break
        primary_level = levels[-1]
        common_size = primary_level["mesh_mm"]
        good = summary["primary_requested_metrics_passed"]
        for thickness in thicknesses[1:]:
            row = run_level(tool, root, base, thickness, common_size, len(levels)+1, wait_seconds)
            good = good and row["force_residual_ratio"] <= balance_tol
            row["mesh_evidence"] = "common mesh setting, single level for this thickness"
            row["primary_level_evidence"] = primary_level["evidence"]
            primary_xyz = primary_level.get("tip_xyz_m")
            current_xyz = row.get("tip_xyz_m")
            row["tip_peak_shift_from_primary_mm"] = None
            if primary_xyz is not None and current_xyz is not None:
                row["tip_peak_shift_from_primary_mm"] = 1000 * math.dist(primary_xyz, current_xyz)
            levels.append(row)
            write_json(root / "summary.json", summary)
        summary["status"] = "complete" if good else "numerical_evidence_incomplete"
        return 0 if good else 3
    except Exception as error:
        summary.update(status="execution_failed", error=str(error))
        raise
    finally:
        write_json(root / "summary.json", summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--tool", type=Path, default=Path(__file__).with_name("sw-static.ps1"))
    parser.add_argument("--wait-seconds", type=int, default=0)
    args = parser.parse_args()
    if args.wait_seconds < 0:
        parser.error("Wait duration must be nonnegative")
    sys.exit(execute(args.spec.resolve(), args.output.resolve(), args.tool.resolve(strict=True), args.wait_seconds))
