import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

from decision import action, decide, matches_metric
from evaluate import evaluate


HERE = Path(__file__).resolve().parent


class DecisionTests(unittest.TestCase):
    def test_published_decision_vectors(self):
        fixtures = json.loads((HERE / "cases" / "decision-cases.json").read_text(encoding="utf-8"))
        for sample in fixtures["cases"]:
            row = dict(fixtures["defaults"], **sample)
            with self.subTest(sample=row["id"]):
                result = decide(row["limit"], row["value"], row["basis"], row["band"],
                                validity=row["upstream_validity"], reason=row.get("reason","EVIDENCE_MISSING"))
                self.assertEqual(action(result,row), row["expect"]["action"])
                for key in ("validity","compliance","nominal_margin","nominal_gap"):
                    self.assertEqual(result[key], row["expect"][key])

    def test_projection_and_legacy_downward_scope(self):
        observed = dict(quantity="displacement",component="projection",direction=[0.6,0.8,0],
                        value_mode="positive_magnitude",aggregation="max",frame="model_global",
                        region_ref="free_end",sampling="nodal",unit="mm")
        self.assertTrue(matches_metric(dict(observed),observed))
        self.assertFalse(matches_metric(dict(observed,direction=[-0.6,-0.8,0]),observed))
        actual = dict(observed,component="Y",aggregation="min",value_mode="negative_magnitude")
        actual.pop("direction")
        legacy = {key:value for key,value in actual.items() if key not in {"value_mode","component"}}
        legacy.update(quantity="UY",aggregation="max_downward")
        self.assertTrue(matches_metric(legacy,actual))
        self.assertFalse(matches_metric(legacy,dict(actual,component="X")))

    def test_evaluate_preserves_missing_case_and_rejects_old_design(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            digest = "a"*64
            gate = "G2.reopened_value_matches"
            metric = dict(quantity="displacement",component="Z",value_mode="negative_magnitude",
                          aggregation="min",region_ref="near_end",unit="mm",frame="model_global",sampling="nodal")

            def write(name,value):
                path = root/name
                path.write_text(json.dumps(value),encoding="utf-8")
                return {"path":str(path),"sha256":hashlib.sha256(path.read_bytes()).hexdigest()}

            def pinned_run(case, run, value, design="revision-2", band=None, *, physical=True,
                           numerical=True, check="pass"):
                seal = write(run+"-seal.json",dict(task_id=case,status="sealed",input_manifest_sha256=digest,
                                                   design_revision=design,run_id=run))
                obs = dict(model={"sha256":digest},load_case={"id":case},metric=metric,value=value,
                           numerically_valid=numerical,checks={gate:check},band=band)
                return {"verification":write(run+"-verify.json",dict(schema_version=1,task_id=case,
                        case_result=seal["path"],case_result_sha256=seal["sha256"],input_manifest_sha256=digest,
                        inputs_verified=True,native_reopen_verified=True,physical_checks_passed=physical,
                        run_id=run,design_revision=design,observations={"tip":obs}))}

            def run_cli(selection, registry, name, via_wrapper=False):
                out = root/name
                if via_wrapper and shutil.which("pwsh"):
                    wrapper = HERE.parent/"skills/solidworks-static/scripts/sw-static.ps1"
                    command = ["pwsh","-NoProfile","-File",str(wrapper),"-Action","evaluate",
                               "-InputFile",selection["path"],"-ExpectedSha256",selection["sha256"],
                               "-ContractFile",contract["path"],"-ContractSha256",contract["sha256"],
                               "-InputsFile",registry["path"],"-InputsSha256",registry["sha256"],"-OutputFile",str(out)]
                else:
                    command = [sys.executable,"-X","utf8","-B",str(HERE/"grade.py"),"evaluate","--output",str(out)]
                    for role, ref in (("evaluation-set",selection),("contract",contract),("runs",registry)):
                        command.extend(("--"+role,ref["path"],"--"+role+"-sha256",ref["sha256"]))
                p = subprocess.run(command,capture_output=True,text=True,check=False)
                self.assertTrue(out.exists(),p.stderr)
                return p.returncode,json.loads(out.read_text(encoding="utf-8"))

            criteria = [dict(kind="criterion",schema_version=1,id="tip",case_id=case,metric=metric,
                             required_checks=[gate],decision_basis=basis,limit={"op":"upper","upper":0.1},
                             limit_source="frozen acceptance requirement")
                        for case,basis in (("case-b","point"),("case-a","band"))]
            shared = dict(schema_version=1,contract_id="bracket",design_revision="revision-2")
            contract = write("contract.json",dict(shared,criteria=criteria,case_models={"case-a":digest,"case-b":digest},
                             case_inputs={key: {"input_manifest_sha256": digest} for key in ("case-a", "case-b")}))
            selection = write("set.json",dict(shared,kind="evaluation_set",case_runs=[
                dict(case_id="case-b",primary_run_id="b2",supporting_run_ids=[]),
                dict(case_id="case-a",primary_run_id="a2",supporting_run_ids=["a2b"])]))
            rows = {"b2":pinned_run("case-b","b2",0.104)}
            registry = write("runs.json",dict(schema_version=1,runs=rows))
            code,result = run_cli(selection,registry,"first.json")
            self.assertEqual((code,result["overall"],result["coverage"]["pending"]),(3,"some_unmet",1))
            self.assertEqual([item["compliance"] for item in result["items"]],["unmet","not_evaluated"])

            band = dict(method="independent error bound",lower=.0988,upper=.1008,evidence_run_ids=["a2","a2b"])
            rows["a2"]=pinned_run("case-a","a2",.0998,band=band)
            registry=write("runs.json",dict(schema_version=1,runs=rows))
            _,result=run_cli(selection,registry,"band-missing.json")
            self.assertEqual(result["items"][1]["reason_code"],"BAND_MISSING")
            rows["a2b"]=pinned_run("case-a","a2b",.0999,"revision-1")
            registry=write("runs.json",dict(schema_version=1,runs=rows))
            _,result=run_cli(selection,registry,"old.json")
            self.assertEqual(result["items"][1]["validity"],"invalid")
            self.assertIn("another case, design or run",result["items"][1]["detail"])
            rows["a2b"]=pinned_run("case-a","a2b",.0999)
            registry=write("runs.json",dict(schema_version=1,runs=rows))
            _,result=run_cli(selection,registry,"band-crosses.json",via_wrapper=True)
            self.assertEqual(result["items"][1]["compliance"],"indeterminate")
            self.assertEqual(result["items"][1]["nominal_margin"],.0002)

            for physical, numerical, check, reason in (
                    (False, False, "fail", "REQUIRED_CHECK_FAILED"),
                    (True, False, "fail", "REQUIRED_CHECK_FAILED"),
                    (False, True, "fail", "REQUIRED_CHECK_FAILED"),
                    (False, False, "pass", "BAND_MISSING")):
                with self.subTest(physical=physical, numerical=numerical, check=check):
                    rows["a2b"] = pinned_run("case-a", "a2b", .0999, physical=physical,
                                             numerical=numerical, check=check)
                    registry = write("runs.json", dict(schema_version=1, runs=rows))
                    _, result = run_cli(selection, registry, f"support-{physical}-{numerical}-{check}.json")
                    self.assertEqual(result["items"][1]["reason_code"], reason)
                    if check == "fail":
                        self.assertEqual(result["items"][1]["validity"], "invalid")

    def test_receipt_inputs_are_frozen_for_primary_and_support(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)

            def write(name, record):
                path = root / name
                path.write_text(json.dumps(record), encoding="utf-8")
                return dict(path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest())

            model = {"sha256": "a" * 64}
            metric = dict(quantity="displacement", component="Z", value_mode="signed", aggregation="min",
                          region_ref="tip", unit="mm", frame="model_global", sampling="nodal")
            gate = "G1.load_binding"
            shared = dict(schema_version=1, contract_id="approved service force", design_revision="r1")
            approved_manifest = write("service.json", {"force_N": -16})["sha256"]
            lighter_manifest = write("lighter.json", {"force_N": -8})["sha256"]
            criterion = dict(kind="criterion", schema_version=1, id="tip", case_id="service", metric=metric,
                             required_checks=[gate], decision_basis="point", limit=dict(op="lower", lower=-1),
                             limit_source="service displacement requirement")
            frozen = dict(shared, case_models={"service": model["sha256"]}, criteria=[criterion])
            selection = write("set.json", dict(shared, kind="evaluation_set", case_runs=[
                dict(case_id="service", primary_run_id="primary", supporting_run_ids=["support"])]))

            def receipt(run_id, manifest, force, value):
                identity = dict(task_id="service", design_revision="r1", run_id=run_id, input_manifest_sha256=manifest)
                seal = write(run_id + "-sealed.json", dict(identity, status="sealed"))
                observation = dict(model=model, load_case={"force_N": force}, metric=metric,
                                   numerically_valid=True, value=value, checks={gate: "pass"})
                return dict(verification=write(run_id + "-receipt.json", dict(identity, schema_version=1,
                            inputs_verified=True, native_reopen_verified=True, physical_checks_passed=True,
                            case_result=seal["path"], case_result_sha256=seal["sha256"], observations={"tip": observation})))

            for role, legacy, inconsistent_observation, expected in (
                (None, False, False, ("some_unmet", "valid", "OUTSIDE_LIMIT")),
                ("primary", False, False, ("undetermined", "invalid", "RUN_EVIDENCE_INVALID")),
                ("support", False, True, ("undetermined", "invalid", "RUN_EVIDENCE_INVALID")),
                (None, True, False, ("undetermined", "insufficient", "APPROVED_INPUT_BINDING_MISSING")),
            ):
                with self.subTest(role=role, legacy=legacy):
                    contract = frozen if legacy else dict(frozen, case_inputs={
                        "service": {"input_manifest_sha256": approved_manifest.upper()}})
                    runs = {key: receipt(key, lighter_manifest if key == role else approved_manifest,
                                        -8 if key == role and not inconsistent_observation else -16,
                                        -0.8229 if key == role else -1.6457) for key in ("primary", "support")}
                    args = SimpleNamespace()
                    for name, ref in (("contract", write("contract.json", contract)), ("evaluation_set", selection),
                                      ("runs", write("runs.json", dict(schema_version=1, runs=runs)))):
                        setattr(args, name, Path(ref["path"]))
                        setattr(args, name + "_sha256", ref["sha256"])
                    result = evaluate(args)
                    item = result["items"][0]
                    self.assertEqual((result["overall"], item["validity"], item["reason_code"]), expected)


if __name__ == "__main__":
    unittest.main()
