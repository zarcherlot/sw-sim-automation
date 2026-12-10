
"""Run, seal and independently replay a SOLIDWORKS mesh with a CalculiX modal solve."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime,timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import math
import os
import subprocess
import sys

import numpy as np

from modal_beam import solve_beam, xy_shape_stations, xy_subspace_alignment
from modal_ccx import (
    check_frd_geometry, digest, export_deck, parse_spectrum, read, read_ascii_frd_fields,
    read_binary_displacements, require, solve, write
)

RUNTIME=Path(__file__).resolve().parents[1]
NATIVE=RUNTIME/"scripts/sw-static.ps1"
CCX=RUNTIME/"solver/ccx_static.exe"


def as_ref(path, root):
    return {"path":path.resolve().relative_to(root.resolve()).as_posix(),"sha256":digest(path)}


def pinned(ref, root):
    path=(root/ref["path"]).resolve()
    require(path.is_relative_to(root.resolve()) and digest(path)==ref["sha256"],f"Artifact differs: {path}")
    return path


def native_mesh(request, directory, log):
    cmd=["pwsh","-NoProfile","-File",str(NATIVE),"-Action","export-modal-mesh","-InputFile",str(request),
         "-OutputDirectory",str(directory),"-NativeWaitSeconds","45"]
    r=subprocess.run(cmd,capture_output=True,encoding="utf-8",errors="replace",check=False,timeout=300)
    write(log,{"command":cmd,"exit_code":r.returncode,"stdout":r.stdout,"stderr":r.stderr})
    require(r.returncode==0,f"Cannot archive the native modal mesh. See {log}")


def shapes(path):
    modes = {}
    for index, _, vectors in read_ascii_frd_fields(path, {"DISP": 3}):
        if index is None:
            continue
        require(index not in modes, "Duplicate modal displacement block.")
        modes[index] = vectors
    return modes


def mode_evidence(calc, engine):
    if engine=="beam":
        solved=read(calc/"spectrum.json")
        return solved["modes"], {int(i):row for i,row in solved["signatures"].items()}
    modes=parse_spectrum(calc/"modal.dat")
    transfer=read(calc/"transfer.json")
    deck=calc/"modal.inp"
    constraints={}
    region=False
    for line in deck.read_text(encoding="ascii").splitlines():
        if line=="*BOUNDARY":
            region=True
        elif line.startswith("*"):
            region=False
        elif region:
            node,degree,_=map(int,line.split(",")[:3])
            if degree<=3:
                constraints.setdefault(node,[]).append(degree-1)
    native_ids=transfer["native_ids"]
    equations = transfer.get("constraint_equations", {})
    field_path=calc/"modal.frd"
    field_encoding=transfer.get("field_encoding","ascii")
    require(field_encoding in ("ascii","binary"),"Unknown modal field encoding.")
    if field_encoding=="binary":
        frd_modes=read_binary_displacements(field_path,range(1,len(native_ids)+1),modes)
    else:
        frd_modes=shapes(field_path)
    signature={}
    for mode in modes:
        number=mode["mode"]
        raw=frd_modes.get(number)
        require(raw is not None and all(i in raw for i in range(1,len(native_ids)+1)),
                f"Modal vector {number} does not cover the transferred nodes.")
        vectors=np.array([raw[i] for i in range(1,len(native_ids)+1)],dtype=float)
        peak=float(np.linalg.norm(vectors,axis=1).max())
        require(peak>0,"Expected a nonzero modal vector.")
        squares=np.sum(vectors*vectors,axis=0)
        frames=transfer.get("cylindrical_transforms",{})
        residual=0.0
        for node,axes in constraints.items():
            vector=raw[node]
            if str(node) in frames:
                vector=np.asarray(frames[str(node)]) @ vector
            residual=max(residual,max(abs(vector[axis]) for axis in axes))
        for node, rows in equations.items():
            vector = raw[int(node)]
            for terms in rows:
                if all(dof <= 3 for dof, _ in terms):
                    residual = max(residual, abs(sum(value*vector[dof-1] for dof,value in terms)))
        signature[number]={"components":(squares/squares.sum()).tolist(),"translation_constraint_residual":float(residual)/peak,
                           "peak_native_node":native_ids[int(np.argmax(np.linalg.norm(vectors,axis=1)))]}
    return modes,signature


def request_data(card, inputs, study, scale):
    source=(inputs/card["model"]).resolve()
    require(source.is_relative_to(inputs.resolve()) and digest(source)==card["model_sha256"],"Approved part changed.")
    payload={"model":source.as_posix(),"model_sha256":card["model_sha256"],"study":study["name"],
             "configuration":study["configuration"],"mesh_scale":scale}
    if study.get("nominal_mesh_mm",card.get("nominal_mesh_mm")) is not None:
        payload["nominal_mesh_mm"]=study.get("nominal_mesh_mm",card.get("nominal_mesh_mm"))
    return payload


def calculation_engine(study):
    engine = study["calculation"].get("engine", "ccx")
    require(engine in ("beam", "ccx"), f"Unknown independent modal engine {engine!r}.")
    return engine


def xy_subspace_thresholds(card):
    thresholds = {}
    for study in card["studies"]:
        calculation = study["calculation"]
        if "xy_subspace_mac_min" not in calculation:
            continue
        sid = study.get("id", study["name"])
        threshold = calculation["xy_subspace_mac_min"]
        require(type(threshold) in (int, float) and 0 < threshold <= 1,
                f"XY subspace MAC threshold for {sid} must be in (0, 1].")
        require(calculation_engine(study) == "beam" and calculation.get("mode_family") == "xy",
                f"XY subspace MAC threshold for {sid} requires the XY beam solver.")
        xy_shape_stations(calculation.get("shape_points_m"))
        require(any(target["study_id"] == sid for target in card["metrics"]),
                f"XY subspace MAC threshold for {sid} requires an approved modal metric group.")
        thresholds[sid] = threshold
    return thresholds


def approved_solver(card, inputs):
    entry = card.get("solver_path")
    solver = (inputs / entry).resolve() if entry else CCX
    require(solver.is_file(), f"CalculiX is missing at {solver}. Supply solver_path and its approved SHA-256.")
    require(digest(solver)==card.get("solver_sha256","").lower(),"Pinned CalculiX executable differs.")
    return solver


def solve_level(series, calculation, engine, solver=None):
    native, output=series/"native", series/engine
    if engine=="beam":
        solve_beam(native,output,calculation)
    else:
        solve(native,output,calculation,solver if solver is not None else CCX)
    modes,signatures=mode_evidence(output,engine)
    write(series/"mode-evidence.json",{"modes":modes,"signatures":signatures})


def run_directory(attempt, run):
    directory = (attempt / run["series"]).resolve()
    require(directory.is_relative_to(attempt), "Modal mesh level path escapes attempt.")
    return directory


def run_calculation(card, study):
    encoded = json.dumps(study["calculation"], sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    settings = {"engine": calculation_engine(study), "calculation_sha256": sha256(encoded).hexdigest()}
    if settings["engine"] == "ccx":
        settings["solver_sha256"] = card["solver_sha256"].lower()
    return settings


def check_run_identity(card, inputs, study, run, directory, *, legacy=False):
    request = read(directory / "native/request.json")
    require(request == request_data(card, inputs, study, run["scale"]),
            f"Native request differs from the approved study in {directory}. Use a new attempt for revised inputs.")
    settings = run_calculation(card, study)
    require(run["engine"] == settings["engine"], f"Independent solver differs from the approved mode in {directory}.")
    if legacy and "calculation_sha256" not in run:
        return request
    require(all(run.get(key) == value for key, value in settings.items()),
            f"Saved calculation settings are missing or differ in {directory}. Use a new attempt for this task card.")
    return request


def write_run_record(path, value):
    with TemporaryDirectory(prefix=".modal-record-", dir=path.parent.parent) as staging:
        staged = Path(staging) / path.name
        write(staged, value)
        os.replace(staged, path)


@contextmanager
def locked_attempt(attempt):
    attempt.parent.mkdir(parents=True, exist_ok=True)
    with (attempt.parent / f".{attempt.name}.modal.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(f"Another modal command is writing {attempt}. Retry after it exits.") from error
        yield


def compute(inputs, attempt, scales, selected):
    require(not (attempt/"case-result.json").exists(), "Modal attempt is already sealed. Use a new attempt to solve again.")
    card=read(inputs/"task.json")
    studies = {s.get("id", s["name"]): s for s in card["studies"]}
    require(len(studies)==len(card["studies"]) and set(selected)<=studies.keys(),
            "Requested modal study is not uniquely approved.")
    xy_subspace_thresholds(card)
    chosen = [studies[sid] for sid in selected] if selected else list(studies.values())
    journal=attempt/"runs.json"
    runs=read(journal) if journal.exists() else []
    recorded = {(row["study_id"], row["scale"]): row for row in runs}
    require(len(recorded) == len(runs), "Repeated modal level.")
    for prior in runs:
        sid = prior["study_id"]
        require(sid in studies, f"Journal study {sid!r} is absent from the task card. Use a new attempt for revised inputs.")
        check_run_identity(card, inputs, studies[sid], prior, run_directory(attempt, prior))
    solver = approved_solver(card, inputs) if any(calculation_engine(study)=="ccx" for study in chosen) else None
    attempt.mkdir(parents=True,exist_ok=True)
    errors=[]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending=[]
        for number,study in enumerate(card["studies"],start=1):
            sid=study.get("id",study["name"])
            if selected and sid not in selected:
                continue
            for scale in scales:
                if (sid,scale) in recorded:
                    continue
                prefix=f"s{number}-{round(scale*1000):04d}"
                series=attempt/prefix
                trial=0
                while series.exists():
                    trial+=1
                    series=attempt/f"{prefix}-r{trial}"
                series.mkdir()
                request=series/"request.json"
                write(request,request_data(card,inputs,study,scale))
                settings=run_calculation(card,study)
                try:
                    native_mesh(request,series/"native",series/"native-command.json")
                except (ValueError, subprocess.SubprocessError) as exc:
                    errors.append(str(exc))
                    break
                record={"study_id":sid,"scale":scale,**settings,
                        "series":series.relative_to(attempt).as_posix()}
                pending.append((record,pool.submit(solve_level,series,study["calculation"],settings["engine"],solver)))
            if errors:
                break
        for record,future in pending:
            try:
                future.result()
            except (ValueError, subprocess.SubprocessError, OSError) as exc:
                errors.append(f"{record['series']}: {exc}")
            else:
                runs.append(record)
                write_run_record(journal,runs)
    require(not errors,"\n".join(errors))


def measured(card, runs, attempt):
    keys = [target["key"] for target in card["metrics"]]
    require(keys and all(isinstance(key,str) and key.strip() for key in keys) and len(set(keys))==len(keys),
            "Declare unique nonempty modal metric IDs.")
    calculations = {study.get("id", study["name"]): study["calculation"] for study in card["studies"]}
    thresholds = xy_subspace_thresholds(card)
    all_runs={}
    for row in runs:
        folder=run_directory(attempt,row)
        record=read(folder/"native/modal-run.json")
        mesh=read(folder/"native/mesh.json")
        modes,signature=mode_evidence(folder/row["engine"],row["engine"])
        if (folder/"mode-evidence.json").is_file():
            provisional=read(folder/"mode-evidence.json")
            expected={"modes":modes,"signatures":{str(i):value for i,value in signature.items()}}
            require(provisional==expected,"Stored modal vector evidence differs.")
        key=(row["study_id"],row["scale"])
        require(key not in all_runs,"Repeated modal level.")
        all_runs[key]={"record":record,"size_mm":mesh["size_m"]*1000,"modes":modes,"signature":signature}
        calculation = calculations[row["study_id"]]
        if row["engine"] == "beam" and calculation.get("mode_family") == "xy":
            all_runs[key]["xy"] = True
            if "shape_points_m" in calculation:
                evidence = read(folder/"beam/xy-shapes.json")
                require(evidence["points_m"] == calculation["shape_points_m"], "XY shape stations differ from the approved card.")
                all_runs[key]["xy_shapes"] = evidence
    results=[]
    for target in card["metrics"]:
        series=[]
        sid=target["study_id"]
        mode_ids=target["modes"]
        require(mode_ids and len(set(mode_ids)) == len(mode_ids),
                f"{target['key']} requires one or more unique full-spectrum mode numbers.")
        xy_shapes = []
        for (ident,scale),data in sorted(all_runs.items(),key=lambda row:-row[0][1]):
            if sid!=ident:
                continue
            freqs=[]
            vectors=[]
            for i in mode_ids:
                require(1<=i<=len(data["modes"]),f"Requested modal index {i} is absent.")
                eigen=data["modes"][i-1]
                require(eigen["mode"]==i and eigen["hz"]>0 and eigen["eigenvalue_rad2_s2"]>0,
                        f"Reference mode {i} is not a positive elastic mode.")
                if data.get("xy"):
                    require(eigen["family"] == "xy", f"Full-order reference mode {i} is outside the XY family.")
                freqs.append(eigen["hz"])
                vectors.append(data["signature"][i])
            series.append({"mesh_scale":scale,"size_mm":data["size_mm"],"nodes":data["record"]["reopened"]["nodes"],
                           "elements":data["record"]["reopened"]["elements"],"modes":mode_ids,
                           "individual_frequencies":freqs,"vectors":vectors,"value":math.fsum(freqs)/len(freqs)})
            if data.get("xy"):
                series[-1]["xy_orders"] = [data["modes"][i-1]["xy_order"] for i in mode_ids]
                series[-1]["frequency_range_hz"] = [min(freqs), max(freqs)]
                if "xy_shapes" in data:
                    xy_shapes.append(data["xy_shapes"])
        require(len(series)>=2, f"{target['key']} requires two native meshes.")
        coarse,fine=series[-2:]
        change=abs(coarse["value"]-fine["value"])/fine["value"]
        spectral=max(abs(a-b)/b for a,b in zip(coarse["individual_frequencies"],fine["individual_frequencies"]))
        grew=coarse["nodes"]<fine["nodes"] and coarse["elements"]<fine["elements"]
        field=max(v["translation_constraint_residual"] for s in series for v in s["vectors"])
        results.append({"key":target["key"],"study_id":sid,"unit":"Hz","value":fine["value"],"levels":series,
                        "fine_mesh_relative_change":change,"worst_member_mesh_change":spectral,"mesh_growth":grew,
                        "mesh_gate":grew and spectral<=card["frequency_mesh_relative"],
                        "translation_constraint_residual":field,
                        "translation_constraint_gate":field<=card["translation_constraint_relative"]})
        threshold = thresholds.get(sid)
        if threshold is not None or xy_shapes:
            require(len(xy_shapes) == len(series), f"Incomplete XY shape coverage for {target['key']} across beam meshes.")
            alignment = xy_subspace_alignment(*xy_shapes[-2:], target["modes"])
            alignment["mesh_scales"] = [coarse["mesh_scale"], fine["mesh_scale"]]
            if threshold is not None:
                results[-1]["xy_subspace_gate"] = min(alignment["mac"]) >= threshold
                alignment["threshold"] = threshold
            results[-1]["xy_subspace"] = alignment
    return results


def seal(inputs, attempt):
    output=attempt/"case-result.json"
    require(not output.exists(),"Result is already sealed.")
    manifest=inputs/"input-manifest.json"
    card=read(inputs/"task.json")
    runs=read(attempt/"runs.json")
    studies = {study.get("id", study["name"]): study for study in card["studies"]}
    require(len(studies) == len(card["studies"]), "The task card repeats a modal study ID.")
    for run in runs:
        require(run["study_id"] in studies, f"Unknown modal study in journal: {run['study_id']}.")
        check_run_identity(card, inputs, studies[run["study_id"]], run, run_directory(attempt, run))
    metrics=measured(card,runs,attempt)
    files=[as_ref(f,attempt) for f in sorted(attempt.rglob("*")) if f.is_file()]
    identity = {key:card[key] for key in ("design_revision","run_id") if key in card}
    require(len(identity) in (0,2) and all(isinstance(value,str) and value for value in identity.values()),
            "Approve both design_revision and run_id when using multi-case evaluation.")
    write_run_record(output,{"schema_version":1,"task_id":card["task_id"],"status":"sealed","input_manifest_sha256":digest(manifest),
                  "input_files":read(manifest)["files"],"native_runs":runs,"artifacts":files,"measurements":metrics,
                  "method":card["solver_method"],**identity})
    print(json.dumps({"case_result":output.as_posix(),"sha256":digest(output)}))


def scope_fields(value):
    if isinstance(value, dict):
        return {key: scope_fields(item) for key,item in value.items() if item is not None}
    if isinstance(value, list):
        return [scope_fields(item) for item in value]
    return value


def verified_observations(card, metrics, definitions, physical_checks_passed):
    observations = {}
    for row in metrics:
        definition = definitions[row["study_id"]]
        representation = {0:"solid",1:"shell",2:"shell",3:"mixed",4:"beam"}[definition["mesh_type"]]
        boundaries = [b for b in definition["boundaries"] if b["State"] == 0]
        physical_boundaries = [
            {"name": b["Name"], "parameters": b["parameters"],
             "reference": b.get("reference"), "entities": [s.get("geometry") for s in b["selected"]]}
            for b in boundaries
        ]
        ids = row["levels"][-1]["modes"]
        scoped = bool(definition["materials"]) and all(
            isinstance(b["parameters"],dict) and b["selected"] and all(s.get("geometry") for s in b["selected"])
            for b in boundaries)
        physical = physical_checks_passed and scoped and row["mesh_gate"] and (
            row["translation_constraint_gate"] and row.get("xy_subspace_gate",True))
        observations[row["key"]] = {
            "model": {"sha256": card["model_sha256"], "configuration": definition["configuration"],
                      "study": definition["study"], "representation": representation},
            "load_case": {"analysis_type": "linear_modal", "result_step": 1,
                          "material": scope_fields(definition["materials"]), "restraints": scope_fields(physical_boundaries),
                          "loads": [], "connections": scope_fields(definition.get("contact"))},
            "metric": {"quantity":"frequency","component":"mode_frequency",
                       "aggregation":"mode" if len(ids)==1 else "arithmetic_mean","sampling":"eigensystem",
                       "frame":"model_global","region":"whole_model","surface":"not_applicable","value_mode":"magnitude",
                       "unit":"Hz","mode_numbers":ids,
                       "mode_family":"xy" if "xy_orders" in row["levels"][-1] else "full_spectrum"},
            "value":row["value"],
            "numerically_valid":physical,
            "checks":dict.fromkeys(("G0.metric_and_conditions_defined","G1.study_readback_matches",
                                   "G2.mesh_and_solve_ok","G2.reopened_value_matches"),"pass") if physical else {},
        }
    return observations


def verify(inputs, attempt, reported, thread, output):
    card=read(inputs/"task.json")
    result=attempt/"case-result.json"
    manifest=inputs/"input-manifest.json"
    sealed=read(result)
    require(digest(result)==reported and sealed["status"]=="sealed" and sealed["task_id"]==card["task_id"]
            and digest(manifest)==sealed["input_manifest_sha256"],"Seal or case identity differs.")
    thresholds = xy_subspace_thresholds(card)
    identity = {key:sealed[key] for key in ("design_revision","run_id") if key in sealed}
    require(identity=={key:card[key] for key in ("design_revision","run_id") if key in card},
            "Sealed modal run identity differs from the approved task.")
    approved_inputs=set()
    for entry in read(manifest)["files"]:
        path=pinned(entry,inputs)
        require(path.stat().st_size==entry["bytes"],"Approved input length differs.")
        approved_inputs.add(path)
    require({(inputs/"task.json").resolve(),(inputs/card["model"]).resolve()} <= approved_inputs,
            "The modal input manifest must approve the task card and source CAD.")
    selected_ids={run["study_id"] for run in sealed["native_runs"]}
    if any(calculation_engine(study)=="ccx" for study in card["studies"]
           if study.get("id",study["name"]) in selected_ids):
        approved_solver(card,inputs)
    artifacts = {pinned(entry,attempt) for entry in sealed["artifacts"]}
    require(not output.resolve().is_relative_to(attempt.resolve()), "Place the independent receipt outside the sealed attempt.")
    definitions={}
    for run in sealed["native_runs"]:
        approved=[s for s in card["studies"] if s.get("id",s["name"])==run["study_id"]]
        require(len(approved)==1,"Unknown or ambiguous study.")
        study=approved[0]
        loc=run_directory(attempt,run)
        engine=calculation_engine(study)
        require(run["engine"]==engine,"Independent solver differs from the approved mode.")
        native,calc=loc/"native",loc/engine
        required_files = [native/"request.json",native/"modal-run.json",native/"definition.json",native/"mesh.json",
                          calc/"spectrum.json",loc/"mode-evidence.json"]
        required_files.extend(native/folder/name for folder in ("mesh-live","mesh-reopened")
                              for name in ("nodes.csv","elements.csv"))
        if engine=="ccx":
            required_files.extend(calc/name for name in ("modal.inp","modal.frd","modal.dat","transfer.json","ccx.stdout"))
        elif "shape_points_m" in study["calculation"]:
            required_files.append(calc/"xy-shapes.json")
        require(set(required_files)<=artifacts,"The independent check found unsealed modal evidence.")
        request=check_run_identity(card,inputs,study,run,loc,legacy=True)
        summary=read(native/"modal-run.json")
        require(summary["study"]==request["study"] and summary["configuration"]==request["configuration"] and
                summary["source_sha256"]==request["model_sha256"] and summary["mesh_scale"]==request["mesh_scale"] and
                summary["native_solver_invoked"] is False,"Native mesh provenance differs.")
        definition=read(native/"definition.json")
        require(definition["configuration"]==request["configuration"] and definition["study"]==request["study"],
                "Native modal definition belongs to another study.")
        earlier=definitions.get(run["study_id"])
        if earlier is None or run["scale"] < earlier[0]:
            definitions[run["study_id"]]=(run["scale"],definition)
        reopen=summary["reopened"]
        for name in ("nodes","elements"):
            hashes=[digest(native/directory/(name+".csv")) for directory in ("mesh-live","mesh-reopened")]
            require(hashes==[reopen[name+"_sha256"]]*2, f"Native mesh {name} do not match on reopening.")
        with TemporaryDirectory(prefix="sw-modal-deck-") as folder:
            if engine=="beam":
                archived=read(calc/"spectrum.json")
                modes,signatures=solve_beam(native,Path(folder),study["calculation"])
                require(len(modes)==len(archived["modes"]) and all(
                    a["mode"]==b["mode"] and math.isclose(a["hz"],b["hz"],rel_tol=2e-7,abs_tol=4e-4)
                    for a,b in zip(modes,archived["modes"])),"Independent beam eigenproblem did not replay.")
                if study["calculation"].get("mode_family") == "xy":
                    require([(row["family"], row["xy_order"]) for row in modes] ==
                            [(row["family"], row["xy_order"]) for row in archived["modes"]],
                            "The replayed full-order XY family differs.")
                    if "shape_points_m" in study["calculation"]:
                        original = read(calc/"xy-shapes.json")
                        replayed = read(Path(folder)/"xy-shapes.json")
                        for target in card["metrics"]:
                            if target["study_id"] == run["study_id"]:
                                alignment = xy_subspace_alignment(original, replayed, target["modes"])
                                require(min(alignment["mac"]) > 1-1e-7, "The replayed XY modal subspace differs.")
            else:
                regenerated=export_deck(native,Path(folder),study["calculation"])
                require(digest(regenerated)==digest(calc/"modal.inp"),"CalculiX deck differs from native mesh transfer.")
                require(read(calc/"transfer.json").get("field_encoding","ascii")==
                        study["calculation"].get("field_encoding","ascii"),"Modal field encoding differs from the approved calculation.")
                recorded=read(calc/"spectrum.json")
                geometry=check_frd_geometry(regenerated,calc/"modal.frd")
                require(recorded.get("geometry_verification",geometry)==geometry,"Archived FRD geometry verification differs.")
                require(recorded["modes"]==parse_spectrum(calc/"modal.dat") and
                        recorded["solver_sha256"]==card["solver_sha256"] and
                        b"*ERROR" not in (calc/"ccx.stdout").read_bytes().upper(),"CalculiX archive differs.")
                count=study["calculation"].get("rigid_modes")
                if count is not None:
                    frequencies=[x["hz"] for x in recorded["modes"]]
                    require(len(frequencies)>count and all(abs(f)<abs(frequencies[count])*1e-3 for f in frequencies[:count]),
                            "Independent spectrum does not show the expected leading rigid modes.")
    metrics=measured(card,sealed["native_runs"],attempt)
    require(metrics==sealed["measurements"],"Modal samples do not agree with the seal.")
    studies=[]
    for sid in dict.fromkeys(row["study_id"] for row in metrics):
        rows=[row for row in metrics if row["study_id"]==sid]
        controlling=max(rows,key=lambda row:row["worst_member_mesh_change"])
        studies.append({"id":sid,"metric":{"key":controlling["key"],"unit":"Hz"},"levels":controlling["levels"],
                        "fine_mesh_relative_change":controlling["worst_member_mesh_change"]})
    checks={"all_published_metrics_sampled":len(metrics)==len(card["metrics"]),
            "frequency_mesh_gates":all(row["mesh_gate"] for row in metrics),
            "modal_translation_constraints":all(row["translation_constraint_gate"] for row in metrics)}
    if thresholds:
        checks["modal_xy_subspaces"] = all(row["xy_subspace_gate"] for row in metrics if row["study_id"] in thresholds)
    physical_checks_passed=all(checks.values())
    observations=verified_observations(card,metrics,{key:value[1] for key,value in definitions.items()},physical_checks_passed)
    output.parent.mkdir(parents=True,exist_ok=True)
    write(output,{"schema_version":1,"task_id":card["task_id"],"case_thread_id":thread,"inputs_verified":True,
                  "native_reopen_verified":True,"native_result_scope":"mesh only","method":sealed["method"],
                  "physical_checks_passed":physical_checks_passed,"checks":checks,"case_result":result.as_posix(),
                  "case_result_sha256":reported,"input_manifest_sha256":digest(manifest),
                  "approved_model_sha256":card["model_sha256"],"verified_utc":datetime.now(timezone.utc).isoformat(),
                  "studies":studies,"metrics":metrics,"observations":observations,**identity})
    print(json.dumps({"verification":output.as_posix(),"sha256":digest(output),"checks":checks}))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs",type=Path)
    parser.add_argument("attempt",type=Path)
    actions=parser.add_subparsers(dest="command",required=True)
    launch=actions.add_parser("solve")
    launch.add_argument("--scale",type=float,action="append")
    launch.add_argument("--study",action="append",default=[])
    actions.add_parser("seal")
    proof=actions.add_parser("verify")
    proof.add_argument("reported")
    proof.add_argument("thread")
    proof.add_argument("receipt",type=Path)
    step = actions.add_parser("step-response", help="Reconstruct a constant step load on a verified modal basis.")
    step.add_argument("card", type=Path, help="Modal projection card relative to the input directory.")
    plate = actions.add_parser("plate-projection", help="Build a thick-plate pressure projection on a reopened rectangular Tri6 mesh.")
    plate.add_argument("card", type=Path, help="Verified saved plate settings and pinned mesh tables.")
    curve = actions.add_parser("curve-response", help="Reconstruct a tabulated load and sample the declared time windows.")
    curve.add_argument("card", type=Path, help="Modal projection card relative to the input directory.")
    harmonic = actions.add_parser("harmonic-response", help="Compute a steady-state frequency sweep and channel-specific peaks.")
    harmonic.add_argument("card", type=Path, help="Harmonic projection card relative to the input directory.")
    random = actions.add_parser("pressure-psd", help="Compute one-sided auto-PSD peaks and band RMS for a fully coherent pressure.")
    random.add_argument("card", type=Path, help="Pressure projection card relative to the input directory.")
    args=parser.parse_args()
    inputs,attempt=args.inputs.resolve(),args.attempt.resolve()
    if args.command=="solve":
        scales=args.scale or [1.0,0.75]
        require(all(math.isfinite(s) and s>0 for s in scales) and len(set(scales))==len(scales),"Invalid modal mesh scale.")
        with locked_attempt(attempt):
            compute(inputs,attempt,scales,args.study)
    elif args.command=="seal":
        with locked_attempt(attempt):
            seal(inputs,attempt)
    elif args.command in ("step-response", "curve-response", "harmonic-response", "pressure-psd", "plate-projection"):
        path = (inputs / args.card).resolve()
        require(path.is_relative_to(inputs), "The modal response card must be inside the input directory.")
        if args.command == "plate-projection":
            from modal_plate import run_plate
            print(run_plate(path, attempt))
        elif args.command in ("harmonic-response", "pressure-psd"):
            from modal_harmonic_response import run_sweep
            print(run_sweep(path, attempt, random_pressure=args.command == "pressure-psd"))
        else:
            from modal_step_response import run_card
            print(run_card(path, attempt, tabulated=args.command == "curve-response"))
    else:
        verify(inputs,attempt,args.reported,args.thread,args.receipt.resolve())


if __name__=="__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Modal workflow failed: {error}", file=sys.stderr)
        sys.exit(2)
