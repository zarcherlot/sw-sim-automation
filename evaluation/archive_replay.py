"""Read-only v1 receipt migration. No ledger writer or workbook imports."""
import argparse
import csv
from decimal import Decimal
import hashlib
import json
from pathlib import Path


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(fields):
    result = {}
    for key, value in fields:
        require(key not in result, f"duplicate JSON field {key}")
        result[key] = value
    return result


def decode(text):
    def reject(value):
        raise ValueError(f"nonfinite value {value}")
    return json.loads(text, object_pairs_hook=unique, parse_constant=reject)


def read(path, expected=None):
    raw = Path(path).read_bytes()
    if expected:
        require(hashlib.sha256(raw).hexdigest() == expected.lower(), f"digest mismatch {path}")
    return decode(raw.decode("utf-8-sig"))


def inputs(root, row):
    ledger = (root / row["ledger"]).resolve(strict=True)
    require(ledger.is_relative_to(root), "ledger outside root")
    case, = [c for c in read(ledger)["cases"] if c["task_id"] == row["task"]]
    records = []
    for field in ("verification", "comparison"):
        path = (ledger.parent/case[field]).resolve(strict=True)
        require(path.is_relative_to(ledger.parent) and path == Path(row[field]).resolve(), "foreign receipt")
        record = read(path, case[field+"_sha256"])
        require(record["task_id"] == row["task"], "task mismatch")
        records.append(record)
    v,c = records
    require(c["independent_verification_sha256"].lower() == case["verification_sha256"].lower(), "verification mismatch")
    require((ledger.parent/c["independent_verification"]).resolve(strict=True)==Path(row["verification"]).resolve(),
            "foreign verification pointer")
    sealed = (ledger.parent/v["case_result"]).resolve(strict=True)
    require(sealed.is_relative_to(ledger.parent), "foreign attempt")
    seal = read(sealed,v["case_result_sha256"])
    require(seal["status"] == "sealed" and seal["task_id"] == row["task"] and
            case["input_manifest_sha256"].lower() == seal["input_manifest_sha256"].lower(), "attempt mismatch")
    manifest = (ledger.parent/case["input_directory"]/"input-manifest.json").resolve(strict=True)
    require(manifest.is_relative_to(ledger.parent), "foreign input manifest")
    require(sha(manifest) == case["input_manifest_sha256"].lower(), "input manifest mismatch")
    links = {key:case[key] for key in ("verification_sha256","comparison_sha256","input_manifest_sha256")}
    links.update(case_result_sha256=v["case_result_sha256"], ledger_sha256=sha(ledger),
                 verification=str(row["verification"]),comparison=str(row["comparison"]),case_result=str(sealed))
    return v,c,seal,links


def extract(proof, metric):
    # Explicit schema bindings, never search by proximity to a published target.
    for group in ("open_outputs","open_results","open_solid_finest","outputs"):
        if metric in proof.get(group, {}):
            return proof[group][metric], f"/{group}/{metric}", "independent", ""
    if metric == "lambda1":
        field = "hex20_lambda1" if "hex20_lambda1" in proof else "lambda1"
        return proof[field], "/"+field, "independent", ""
    if metric == "F_cr_N_per_mm":
        return proof["clamped_radial_free_factor_N_per_mm"], "/clamped_radial_free_factor_N_per_mm", "independent", ""
    if "native_finest_mm" in proof:
        study = {"dy_D_inplane_mm":"Mz","dz_D_outofplane_mm":"My"}[metric]
        return proof["native_finest_mm"][study], "/native_finest_mm/"+study, "native", study
    if "studies" in proof:
        (idx,study), = [(i,s) for i,s in enumerate(proof["studies"]) if s["metric"]["key"] == metric]
        base = f"/studies/{idx}"
    else:
        study,base = proof,""
    levels = study["levels"]
    path = base+f"/levels/{len(levels)-1}/"
    field = {"seat_mean_displacement_mm":"seat/node_arithmetic_mean_down_mm",
             "max_von_mises_MPa":"max_von_mises_MPa"}.get(metric, "max_displacement_mm")
    require(metric in ("max_von_mises_MPa","seat_mean_displacement_mm") or metric.endswith("max_displacement_mm"),
            "unregistered measurement")
    level = levels[-1]
    for name in field.split("/"):
        level = level[name]
    return level, path+field, "native", study.get("id","")


def replay(v, c, task, package):
    require(v["inputs_verified"] is True and v["native_reopen_verified"] is True, "incomplete verification")
    outputs = {o["key"]:o for o in task["outputs"]}
    require(len(outputs)==len(task["outputs"]), "duplicate published metric")
    require(task["task_id"]==v["task_id"]==package["task_id"]==c["task_id"], "inconsistent case")
    references = {k:r for k,r in package["references"].items() if r["graded"]}
    single = c.get("metric")
    if isinstance(single, dict):
        single = single["key"]
    metrics = c.get("metrics") or {single:c}
    if isinstance(metrics,list):
        named = {r["key"]:r for r in metrics}
        require(len(named)==len(metrics),"duplicate metric")
        metrics = named
    require(outputs.keys() == references.keys() == metrics.keys(), "metric set mismatch")
    for key, definition in outputs.items():
        measured, path, route, study = extract(v,key)
        item,ref = metrics[key], references[key]
        unit = definition["unit"]
        rule = ref["tol"]
        old = item.get("value",item.get("native_max_displacement_mm",item.get("solidworks_value",item.get("solidworks_mm"))))
        require(unit == item.get("unit","mm" if "native_max_displacement_mm" in item else None), "unit mismatch")
        value,target,tol = map(lambda n:Decimal(str(n)), (measured,ref["value"],rule["value"]))
        require(all(x.is_finite() for x in (value,target,tol)) and tol>=0 and rule["kind"] in ("abs","rel"), "invalid rule")
        limit = tol if rule["kind"] == "abs" else tol*abs(target)
        physical = v.get("physical_checks_passed") is True
        verdict = ("met" if abs(value-target)<=limit else "unmet") if physical else "indeterminate"
        yield dict(task=v["task_id"],study=study,metric=key,unit=unit,definition=definition["definition"],
                   path=path,route=route,physical=physical,observed=measured,historical_display=old,
                   display_agrees=old == measured,reference=target,delta=value-target,limit=limit,
                   relative_error=abs((value-target)/target) if target else None,rule=rule["kind"],tol=tol,
                   basis=rule.get("basis"),source=ref.get("provenance"),recomputed=verdict)


def store(folder, name, data):
    with (folder/(name+".csv")).open("x", encoding="utf-8-sig", newline="") as out:
        writer = csv.DictWriter(out,fieldnames=list(dict.fromkeys(k for row in data for k in row)))
        writer.writeheader()
        writer.writerows(data)


def migrate(audit, catalog, catalog_sha, reference, reference_sha, out):
    root = audit.resolve().parents[1]
    out.mkdir(exist_ok=False)
    def rows(name):
        with (audit/(name+".csv")).open(encoding="utf-8-sig",newline="") as src:
            return list(csv.DictReader(src))

    def index(path,digest):
        require(sha(path) == digest, "unapproved published file")
        entries = list(map(decode,path.read_text(encoding="utf-8-sig").splitlines()))
        keyed = {x["task_id"]:x for x in entries}
        require(len(entries)==len(keyed), "duplicate task")
        return keyed

    tasks,refs = index(catalog,catalog_sha),index(reference,reference_sha)
    overview, detail, screened, repeated, process, pending = [], [], [], [], [], []
    source_map = {}
    observed = []
    seen = set()
    reviewed = rows("CADFEM-cases")
    unique = {(x["batch"],x["task"]) for x in reviewed}
    require(len(reviewed)==len(set(x["task"] for x in reviewed))==len(tasks), "incomplete primary inventory")
    for row in rows("history"):
        code = row["task"]
        kind = row["group"]
        primary = (row["batch"],code) in unique and kind=="CADFEM" and code not in seen
        if primary:
            seen.add(code)
        record = {k:row[k] for k in ("group","batch","task","stage","score","secondary","physical","native_scope","reason")}
        record.update(native_create="unknown",native_reopen="unknown",native_mesh="unknown",independent="unknown",
                      primary=primary,derived="indeterminate",migration="inventory")
        overview.append(record)
        if kind=="CADFEM" and not primary:
            record["migration"]="duplicate"
            continue
        if not row["comparison"] or not row["verification"]:
            record["migration"]="no paired receipts"
            continue
        try:
            v,c,sealed,links = inputs(root,row)
            source_map[row["batch"]+"/"+code] = links
            record["native_reopen"]=v.get("native_reopen_verified","unknown")
            record["native_mesh"]="yes" if "mesh" in str(v.get("native_result_scope","")).lower() else "unknown"
            record["physical"]=v.get("physical_checks_passed","unknown")
            record["migration"]="receipt verified"
            if primary and row["score"] in ("met","unmet"):
                items = list(replay(v,c,tasks[code],refs[code]))
                detail.extend(items)
                record["independent"]=any(x["route"]=="independent" for x in items)
                record["source_of_value"]=",".join(sorted({x["route"] for x in items}))
                states = {x["recomputed"] for x in items}
                record["derived"]="unmet" if "unmet" in states else "met" if states=={"met"} else "indeterminate"
                record["migration"]="published arithmetic replay"
            if kind=="SW26":
                # Preserve verified measurements even where the historical review uses
                # different study IDs or units. Never join by numeric proximity.
                raw = v.get("metrics") or []
                bound = {}
                entries = raw.items() if isinstance(raw,dict) else enumerate(raw)
                for idx,m in entries:
                    if not isinstance(m,dict):
                        m = {"key":idx,"value":m}
                    if type(m.get("value")) not in (float,int):
                        continue
                    key = (m.get("study_id"),m.get("key"),m.get("time_s"),m.get("unit"))
                    pointer = f"/metrics/{idx}"
                    observed.append(dict(task=code,batch=row["batch"],path=pointer,study=key[0],key=key[1],
                                      name=m.get("name"),time_s=key[2],unit=key[3],value=m["value"],
                                      source=m.get("source"),receipt=links["verification_sha256"],status="indeterminate"))
                    if all(x is not None for x in (key[0],key[1],key[3])):
                        bound.setdefault(key,[]).append((pointer,m["value"]))
                metrics = c.get("metrics",[])
                for i,(k,item) in enumerate(metrics.items() if isinstance(metrics,dict) else enumerate(metrics)):
                    if not isinstance(item,dict):
                        continue
                    key=item.get("key") or item.get("metric") or item.get("name") or k
                    parts=[code,item.get("study_id"),item.get("configuration",sealed.get("configuration")),
                           key,item.get("actual_time_s",item.get("time_s")),item.get("published_time_s"),
                           item.get("measured_region",item.get("point_m")),item.get("published_column"),
                           item.get("level"),i]
                    if ("published_time_s" in item and item["published_time_s"] is None
                            and item.get("actual_time_s") is not None and "published_value" in item
                            and "actual_value" in item):
                        repeated.append(dict(task=code,id=json.dumps(parts,ensure_ascii=False),actual=item.get("actual_value"),
                                        target=item.get("published_value"),reason="unknown publication time",status="indeterminate"))
                    if not (item.get("pairable") is True and not item.get("pairing_issues") and
                            v.get("physical_checks_passed") is True and item.get("unit") and
                            all(type(item.get(x)) in (int,float) for x in ("value","reference_value"))):
                        continue
                    paired=bound.get((item.get("study_id"),item.get("key"),item.get("actual_time_s",item.get("time_s")),item["unit"]),[])
                    pointer,raw_value = paired[0] if len(paired)==1 else (None,None)
                    val,target=item["value"],item["reference_value"]
                    scale=target+273.15 if item["unit"] in ("°C","C") else target
                    screened.append(dict(task=code,id=json.dumps(parts,ensure_ascii=False),metric=key,
                                         unit=item["unit"],column=item.get("published_column"),
                                         value=val,reference=target,delta=val-target,abs_delta=abs(val-target),
                                         verification_pointer=pointer,verified_value=raw_value,
                                         equal_if_exact_key=raw_value==val if pointer else None,
                                         ratio=(val-target)/abs(scale) if scale else None,status="indeterminate",
                                         reason="review table only, no approved numerical tolerance",source=row["comparison"]))
            if kind=="RepOD":
                for key, item in c["metrics"].items():
                    check = item.get("numerical_status") in ("met","unmet")
                    (process if check else pending).append(dict(task=code,metric=key,scope=item.get("status_scope"),
                            legacy=item.get("numerical_status"),source=row["comparison"],acceptance="indeterminate"))
        except (OSError, KeyError, ValueError, TypeError, IndexError) as exc:
            record["migration"]="rejected: "+str(exc)
    require(seen==set(tasks), "missing primary cases")
    for name,data in (("measurements",observed),("history",overview),("published",detail),("screened",screened),("repeated",repeated),
                      ("process",process),("unpaired",pending)):
        store(out,name,data)
    (out/"sources.json").write_text(json.dumps(dict(catalog=str(catalog),catalog_sha256=catalog_sha,
             reference=str(reference),reference_sha256=reference_sha,records=source_map),indent=2),encoding="utf8")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    for name in ("audit","catalog","catalog_sha","reference","reference_sha","out"):
        parser.add_argument("--"+name,required=True,type=str if name.endswith("_sha") else Path)
    migrate(**vars(parser.parse_args()))
