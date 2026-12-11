import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from answer_checkpoint import publish_checkpoint


TOOL = Path(__file__).with_name("batch_state.py")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


class BatchStateTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="sw-batch-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.ledger = self.root / "batch.json"
        self.first = self.case("fixture-1")
        self.second = self.case("fixture-2")

    def case(self, name):
        case = self.root / "cases" / name
        inputs, attempt = case / "input", case / "attempt-01"
        inputs.mkdir(parents=True)
        attempt.mkdir()
        source = inputs / "part.step"
        source.write_bytes(b"approved candidate")
        manifest = write(inputs / "input-manifest.json", {
            "task_id": name,
            "files": [{"path": source.name, "bytes": source.stat().st_size, "sha256": digest(source)}],
        })
        audit = write(attempt / "displacement-audit.json", {"verified": True})
        write(attempt / "case-result.json", {
            "schema_version": 1, "task_id": name, "status": "sealed",
            "input_manifest_sha256": digest(manifest),
            "levels": [{"audit": {"path": audit.name, "sha256": digest(audit)}}],
        })
        return {
            "task_id": name, "stage": "prepared", "title": f"batch | {name} | 01", "attempt": 1,
            "input_directory": str(inputs), "input_manifest_sha256": digest(manifest),
            "attempt_directory": str(attempt),
        }

    def proof(self, case):
        attempt = Path(case["attempt_directory"])
        result = attempt / "case-result.json"
        receipt = write(attempt.parent / "verification.json", {
            "schema_version": 1, "task_id": case["task_id"], "case_thread_id": "fixture-thread",
            "inputs_verified": True, "native_reopen_verified": True, "physical_checks_passed": True,
            "case_result": str(result), "case_result_sha256": digest(result),
            "input_manifest_sha256": case["input_manifest_sha256"],
        })
        return receipt

    def score(self, case, receipt, **values):
        rows = {} if "metric" in values else {"metrics": {"tip": {
            "value": 0.05, "reference_value": 0.05, "unit": "mm", "relative_tolerance": 0.05}}}
        return write(receipt.with_name("comparison.json"), {
            "schema_version": 1, "task_id": case["task_id"], "numerical_status": "met", "reference_sha256": "a" * 64,
            "independent_verification": str(receipt), "independent_verification_sha256": digest(receipt),
            **(rows | values),
        })

    def scored_case(self):
        receipt = self.proof(self.first)
        score = self.score(self.first, receipt)
        return dict(self.first, stage="scored", verification=str(receipt), verification_sha256=digest(receipt),
                    comparison=str(score), comparison_sha256=digest(score), score="met")

    def assessment(self, **changes):
        return write(self.root / "assessment.json", {
            "task_id": self.first["task_id"],
            "code": {"decision": "no_change", "reason": "Existing verification handled the evidence."},
            "skill": {"decision": "no_change", "reason": "Instructions resolved the handoff."},
            **changes,
        })

    def setup_ledger(self, *cases, status="running"):
        write(self.ledger, {"schema_version": 1, "status": status, "cases": cases})

    def command(self, *args):
        return [sys.executable, "-X", "utf8", "-B", str(TOOL), "--batch", str(self.ledger), *map(str, args)]

    def run_cli(self, *args, code=0):
        result = subprocess.run(self.command(*args), capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout) if code == 0 else result.stderr

    def test_seal_handoff_uses_ledger_paths_and_rejects_unapproved_files(self):
        attempt = Path(self.first["attempt_directory"])
        result = attempt / "case-result.json"
        skill = write(self.root / "runtime" / "frozen" / "definition.json", {"version": 1})
        manifest = write(skill.parent.parent / "manifest.json", {"files": [
            {"path": skill.name, "bytes": skill.stat().st_size, "sha256": digest(skill)},
        ]})
        solver = write(self.root / "runtime" / "solver.json", {"version": 2})
        case = self.first | {"approved_dependency_roots": {"solver": {
            "directory": solver.parent.relative_to(self.root.parent).as_posix(), "files": {solver.name: digest(solver)},
        }}}
        ledger = {"schema_version": 1, "cases": [case], "skill_versions": {
            "static_frozen_path": str(skill.parent), "static_manifest_path": str(manifest),
            "static_manifest_sha256": digest(manifest),
        }}
        write(self.ledger, ledger)
        old = json.loads(result.read_bytes())
        old["toolchain"] = {"frozen_manifest": {"path": "runtime/manifest.json", "sha256": digest(manifest)}}
        write(result, old)
        self.assertIn("runtime", self.run_cli("check-handoff", case["task_id"], result, digest(result), code=2))
        result.unlink()

        payload = {"artifacts": ["displacement-audit.json"], "frozen_skill": [skill.name],
                   "approved_dependencies": {"solver": [solver.name]}}
        draft = write(attempt / "draft.json", payload | {"artifacts": [str(skill)]})
        self.assertIn("outside", self.run_cli("seal-handoff", case["task_id"], draft, code=2))
        write(draft, payload | {"approved_dependencies": {"solver": [manifest.name]}})
        self.assertIn("not pinned", self.run_cli("seal-handoff", case["task_id"], draft, code=2))
        write(draft, payload)
        original = solver.read_bytes()
        solver.write_bytes(b"wrong build")
        self.assertIn("artifact differs", self.run_cli("seal-handoff", case["task_id"], draft, code=2))
        self.assertFalse(result.exists())
        solver.write_bytes(original)
        sealed = self.run_cli("seal-handoff", case["task_id"], draft)
        self.assertEqual(sealed, self.run_cli("check-handoff", case["task_id"], result, digest(result)))
        self.assertEqual(sealed["verified_files"], 5)
        self.assertEqual(json.loads(result.read_bytes())["toolchain"]["frozen_manifest"]["path"], manifest.name)
        self.assertIn("already exists", self.run_cli("seal-handoff", case["task_id"], draft, code=2))

    def test_handoff_can_repeat_the_pinned_input_list(self):
        self.setup_ledger(self.first)
        result = Path(self.first["attempt_directory"]) / "case-result.json"
        inputs = Path(self.first["input_directory"]) / "input-manifest.json"
        handoff = json.loads(result.read_text(encoding="utf-8"))
        for label in ("input_files", "approved_input_files", "input_snapshot_files"):
            with self.subTest(label=label):
                handoff[label] = json.loads(inputs.read_text(encoding="utf-8"))["files"]
                write(result, handoff)
                receipt = self.run_cli("check-handoff", self.first["task_id"], result, digest(result))
                self.assertEqual(receipt["verified_files"], 1)
                handoff[label][0]["path"] = "other.step"
                write(result, handoff)
                error = self.run_cli("check-handoff", self.first["task_id"], result, digest(result), code=2)
                self.assertIn("input files differ", error)
                del handoff[label]

    def test_sibling_manifest_resolves_only_to_approved_input(self):
        self.setup_ledger(self.first)
        attempt = Path(self.first["attempt_directory"])
        result = attempt / "case-result.json"
        data = json.loads(result.read_text(encoding="utf-8"))
        data["input_manifest"] = {"path": "../input/input-manifest.json",
                                  "sha256": self.first["input_manifest_sha256"]}
        write(result, data)
        self.assertEqual(self.run_cli("check-handoff", "fixture-1", result, digest(result))["verified_files"], 2)
        wrong = attempt.parent / "unapproved.json"
        wrong.write_bytes((attempt.parent / "input/input-manifest.json").read_bytes())
        data["input_manifest"]["path"] = "../unapproved.json"
        write(result, data)
        error = self.run_cli("check-handoff", "fixture-1", result, digest(result), code=2)
        self.assertIn("File is outside", error)

    def test_handoff_verifies_only_pinned_runtime_dependencies(self):
        frozen = self.root / "runtime" / "skill"
        frozen.mkdir(parents=True)
        skill = frozen / "SKILL.md"
        skill.write_bytes(b"frozen skill")
        manifest = write(self.root / "runtime" / "manifest.json", {"files": [
            {"path": skill.name, "bytes": skill.stat().st_size, "sha256": digest(skill)},
        ]})
        tools = self.root / "shared-tool"
        tools.mkdir()
        binary = tools / "pinned.exe"
        binary.write_bytes(b"pinned dependency")
        other = tools / "unapproved.exe"
        other.write_bytes(binary.read_bytes())
        self.first["approved_dependency_roots"] = {
            "native_adapter": {"directory": str(tools), "files": {binary.name: digest(binary)}}
        }
        self.setup_ledger(self.first)
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        ledger["skill_versions"] = {"static_frozen_path": str(frozen), "static_manifest_path": str(manifest),
                                    "static_manifest_sha256": digest(manifest)}
        write(self.ledger, ledger)
        result = Path(self.first["attempt_directory"]) / "case-result.json"
        handoff = json.loads(result.read_text(encoding="utf-8"))
        handoff["dependencies"] = [
            {"root": "frozen_skill", "path": skill.name, "sha256": digest(skill)},
            {"root": "native_adapter", "path": binary.name, "sha256": digest(binary)},
        ]
        write(result, handoff)
        self.assertEqual(self.run_cli("check-handoff", "fixture-1", result, digest(result))["verified_files"], 3)
        handoff["dependencies"][0]["bytes"] = skill.stat().st_size + 1
        write(result, handoff)
        self.assertIn("frozen skill manifest", self.run_cli("check-handoff", "fixture-1", result, digest(result), code=2))
        del handoff["dependencies"][0]["bytes"]
        handoff["dependencies"][1]["path"] = other.name
        write(result, handoff)
        self.assertIn("not pinned for this case", self.run_cli("check-handoff", "fixture-1", result, digest(result), code=2))

    def test_scored_case_blocks_second_dispatch_until_both_decisions(self):
        self.setup_ledger(self.scored_case(), self.second)
        self.assertEqual(self.run_cli("next")["action"], "consolidate")
        old = self.ledger.read_bytes()
        self.run_cli("begin-dispatch", "fixture-2", code=2)
        self.run_cli("record-consolidation", "fixture-1", self.assessment(skill={}), code=2)
        self.assertEqual(self.ledger.read_bytes(), old)
        result = self.run_cli("record-consolidation", "fixture-1", self.assessment())
        self.assertEqual((result["action"], result["task_id"]), ("dispatch", "fixture-2"))
        self.assertEqual(self.run_cli("begin-dispatch", "fixture-2")["action"], "reconcile_dispatch")

    def test_blind_solve_and_review_complete_before_new_case_session(self):
        self.setup_ledger(dict(self.first, stage="running", thread_id="fixture-thread"), self.second)
        receipt = self.proof(self.first)
        first = ("fixture-1", "--thread-id", "fixture-thread")
        self.run_cli("begin-review", *first, "--blind-turn-id", "blind-1", code=2)
        self.assertEqual(self.run_cli("record-verification", "fixture-1", receipt)["action"], "dispatch_review")
        self.assertEqual(self.run_cli("next")["action"], "dispatch_review")
        self.run_cli("begin-review", "fixture-1", "--thread-id", "other-session", "--blind-turn-id", "blind-1", code=2)
        intent = self.run_cli("begin-review", *first, "--blind-turn-id", "blind-1")
        self.assertEqual(intent["action"], "reconcile_review")
        self.assertEqual(self.run_cli("next"), intent)
        key = intent["review"]["key"]
        self.run_cli("begin-review", *first, "--blind-turn-id", "blind-1", code=2)
        self.run_cli("record-review", *first, "--turn-id", "blind-1", code=2)
        reviewing = self.run_cli("record-review", *first, "--turn-id", "review-1")
        self.assertEqual((reviewing["action"], reviewing["thread_id"]), ("wait_review", "fixture-thread"))
        score = self.score(self.first, receipt, review_key=key)
        assessment = self.assessment(review_key=key)
        self.run_cli("record-review-results", "fixture-1", score, assessment, code=2)
        self.run_cli("finish-review", *first, "--turn-id", "unrelated-1", code=2)
        self.run_cli("begin-dispatch", "fixture-2", code=2)
        self.assertEqual(self.run_cli("finish-review", *first, "--turn-id", "review-1")["action"],
                         "record_review_results")
        other_score = self.score(self.first, receipt, review_key="unrelated-key")
        self.run_cli("record-review-results", "fixture-1", other_score, assessment, code=2)
        score = self.score(self.first, receipt, review_key=key)
        self.run_cli("record-review-results", "fixture-1", score, self.assessment(review_key=key, skill={}), code=2)
        self.assertEqual(self.run_cli("next")["action"], "record_review_results")
        result = self.run_cli("record-review-results", "fixture-1", score, self.assessment(review_key=key))
        self.assertEqual((result["action"], result["task_id"]), ("dispatch", "fixture-2"))
        self.run_cli("begin-dispatch", "fixture-2")
        self.run_cli("record-thread", "fixture-2", "--thread-id", "fixture-thread", "--host-id", "local", code=2)
        second = self.run_cli("record-thread", "fixture-2", "--thread-id", "next-session", "--host-id", "local")
        self.assertEqual(second["thread_id"], "next-session")

    def test_review_retry_recovers_in_the_same_case_session(self):
        self.setup_ledger(dict(self.first, stage="running", thread_id="fixture-thread"))
        self.run_cli("record-verification", "fixture-1", self.proof(self.first))
        first = ("fixture-1", "--thread-id", "fixture-thread")
        old = self.run_cli("begin-review", *first, "--blind-turn-id", "blind-1")
        self.run_cli("record-review", *first, "--turn-id", "review-1")
        self.run_cli("retry-review", *first, "--turn-id", "wrong", "--reason", "review did not return", code=2)
        retry = self.run_cli("retry-review", *first, "--turn-id", "review-1", "--reason", "missing report")
        self.assertEqual(retry["action"], "dispatch_review")
        new = self.run_cli("begin-review", *first, "--blind-turn-id", "blind-1")
        self.assertNotEqual(new["review"]["key"], old["review"]["key"])
        self.run_cli("record-review", *first, "--turn-id", "review-1", code=2)
        current = self.run_cli("record-review", *first, "--turn-id", "review-2")
        self.assertEqual(current["review"]["turn_id"], "review-2")

    def test_legacy_batch_is_closed_only_after_post_score_decisions(self):
        self.setup_ledger(self.scored_case(), status="completed")
        self.assertEqual(self.run_cli("next")["action"], "consolidate")
        self.assertEqual(self.run_cli("record-consolidation", "fixture-1", self.assessment())["action"], "complete")
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(ledger["status"], "completed")
        self.assertEqual(ledger["cases"][0]["stage"], "consolidated")
        self.assertIn("workflow_completed_utc", ledger)
        self.assertEqual(self.run_cli("next")["action"], "complete")

    def test_tracker_preserves_legacy_single_metric_reference(self):
        from refresh_workbook import ledger_experiment

        receipt = self.proof(self.first)
        proof = json.loads(receipt.read_bytes())
        score = self.score(self.first, receipt, metric="max_displacement_mm",
                           case_result={"path": proof["case_result"], "sha256": proof["case_result_sha256"]},
                           native_max_displacement_mm=0.5, reference_mm=0.48, relative_tolerance=0.05)
        archive = json.loads(score.read_bytes())
        del archive["schema_version"], archive["reference_sha256"]
        archive["source_evidence"] = [{"path": "published-results.jsonl", "sha256": "a" * 64}]
        write(score, archive)
        case = dict(self.first, stage="scored", score="met", comparison=str(score),
                    comparison_sha256=digest(score), verification=str(receipt), verification_sha256=digest(receipt),
                    consolidation={"code": "applied", "skill": "applied to the batch handoff reference"})
        event = ledger_experiment({"batch_id": "fixture"}, self.ledger, case)
        self.assertEqual((event["code"], event["skill"]), ("已更新", "applied to the batch handoff reference"))
        result, = event["results"]
        self.assertEqual((result["actual"], result["reference"], result["relativeTolerance"]), (0.5, 0.48, 0.05))
        self.assertEqual(result["verdict"], "达标")

    def test_retry_result_adopts_only_a_sealed_subdirectory_in_the_same_session(self):
        current = dict(self.first, stage="running", thread_id="fixture-thread")
        self.setup_ledger(current, self.second)
        original = Path(current["attempt_directory"])
        previous = original / "case-result.json"
        retry = original / "retry"
        field = write(retry / "displacement-audit.json", {"verified": True, "retry": True})
        handoff = json.loads(previous.read_text(encoding="utf-8"))
        handoff["levels"][0]["audit"]["sha256"] = digest(field)
        result = write(retry / "case-result.json", handoff)
        command = ("record-retry-result", "fixture-1", result, digest(result), "--reason", "STEP retry")
        self.run_cli(*command, "--thread-id", "another-session", code=2)
        outcome = self.run_cli(*command, "--thread-id", "fixture-thread")
        self.assertEqual(Path(outcome["attempt_directory"]), retry)
        self.assertTrue(previous.is_file())
        self.assertEqual(self.run_cli("check-handoff", "fixture-1", result, digest(result))["verified_files"], 1)

    def test_terminal_blind_retry_preserves_old_attempt_and_requires_a_new_session(self):
        self.setup_ledger(self.first, self.second)
        task = self.first["task_id"]
        self.run_cli("begin-dispatch", task)
        self.run_cli("record-thread", task, "--thread-id", "first-session", "--host-id", "local")
        adapter = write(self.root / "recovery.json", {"fixture": "pinned adapter"})
        arguments = ("--turn-id", "terminal-first", "--reason", "native coordinate precision")
        self.run_cli("retry-blind", task, "--thread-id", "different-session", *arguments, code=2)
        retry = self.run_cli("retry-blind", task, "--thread-id", "first-session", *arguments, "--adapter", adapter)
        self.assertEqual((retry["action"], retry["attempt"]), ("dispatch", 2))
        self.assertFalse(Path(retry["attempt_directory"]).exists())
        self.assertEqual(retry["retry_adapter"]["sha256"], digest(adapter))
        history = json.loads(self.ledger.read_text(encoding="utf-8"))["cases"][0]["blind_attempts"]
        self.assertEqual(history[0]["thread_id"], "first-session")
        self.assertEqual(history[0]["terminal_turn_id"], "terminal-first")
        self.assertEqual(Path(history[0]["attempt_directory"]), Path(self.first["attempt_directory"]))
        self.assertTrue((Path(history[0]["attempt_directory"]) / "case-result.json").is_file())
        self.run_cli("begin-dispatch", task)
        self.run_cli("record-thread", task, "--thread-id", "first-session", "--host-id", "local", code=2)
        launched = self.run_cli("record-thread", task, "--thread-id", "second-session", "--host-id", "local")
        self.assertEqual((launched["action"], launched["thread_id"]), ("wait_or_verify", "second-session"))

    def test_terminal_retry_resolves_ledger_relative_attempt(self):
        relative = {key: Path(self.first[key]).relative_to(self.root).as_posix()
                    for key in ("input_directory", "attempt_directory")}
        self.setup_ledger(self.first | relative)
        task = self.first["task_id"]
        self.run_cli("begin-dispatch", task)
        self.run_cli("record-thread", task, "--thread-id", "original", "--host-id", "local")
        result = self.run_cli("retry-blind", task, "--thread-id", "original", "--turn-id", "ended",
                              "--reason", "native solver was interrupted")
        previous = Path(self.first["attempt_directory"])
        self.assertEqual(Path(result["attempt_directory"]), previous.with_name("attempt-02"))
        archived = json.loads(self.ledger.read_text(encoding="utf-8"))["cases"][0]["blind_attempts"][0]
        self.assertEqual(Path(archived["attempt_directory"]), previous)

    def test_seal_retry_output_can_be_registered_directly(self):
        current = dict(self.first, stage="running", thread_id="fixture-thread")
        self.setup_ledger(current)
        attempt = Path(current["attempt_directory"])
        previous = attempt / "case-result.json"
        old_sha = digest(previous)
        task = current["task_id"]
        retry = attempt / "retry-01"
        write(retry / "evidence.json", {"recovered": True})
        write(retry / "draft.json", {"artifacts": ["evidence.json"]})
        self.run_cli("seal-handoff", task, "draft.json", "--retry-directory", attempt.parent, code=2)
        unchanged = digest(self.ledger)
        sealed = self.run_cli("seal-handoff", task, "draft.json", "--retry-directory", retry.name)
        self.assertEqual(digest(self.ledger), unchanged)
        result = Path(sealed["path"])
        self.assertEqual(result, retry / "case-result.json")
        self.assertEqual(json.loads(result.read_text(encoding="utf-8"))["artifacts"][0]["path"], "evidence.json")
        recorded = self.run_cli("record-retry-result", task, result, sealed["sha256"],
                                "--thread-id", "fixture-thread", "--reason", "solver recovered")
        self.assertEqual(Path(recorded["attempt_directory"]), retry)
        self.assertEqual(self.run_cli("check-handoff", task, result, sealed["sha256"])["verified_files"], 2)
        self.assertEqual(digest(previous), old_sha)

    def test_nested_handoff_hashes_are_checked(self):
        self.setup_ledger(self.first)
        attempt = Path(self.first["attempt_directory"])
        ready = attempt / "case-result.json"
        approval = digest(ready)
        self.assertEqual(self.run_cli("check-handoff", "fixture-1", ready, approval)["verified_files"], 1)
        write(attempt / "displacement-audit.json", {"verified": False})
        error = self.run_cli("check-handoff", "fixture-1", ready, approval, code=2)
        self.assertIn("Handoff artifact differs", error)

    def test_handoff_checks_registered_input_and_runtime_roots(self):
        self.setup_ledger(self.first)
        source = Path(self.first["input_directory"]) / "part.step"
        frozen = self.root / "runtime/static"
        skill = write(frozen / "sample-skill.json", {"frozen": True})
        tool = write(self.root / "approved-inspector.json", {"verified": True})
        skill_record = {"path": skill.name, "sha256": digest(skill), "bytes": skill.stat().st_size}
        manifest = write(frozen.parent / "manifest.json", {"files": [skill_record]})
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        ledger["skill_versions"] = {"static_frozen_path": str(frozen), "static_manifest_path": str(manifest),
                                    "static_manifest_sha256": digest(manifest),
                                    "approved_inspector": {"path": str(tool), "sha256": digest(tool)}}
        write(self.ledger, ledger)
        result = Path(self.first["attempt_directory"]) / "case-result.json"
        handoff = json.loads(result.read_text(encoding="utf-8"))
        handoff["request"] = {"root": "approved_input", "path": source.name, "sha256": digest(source)}
        handoff["toolchain"] = {"frozen_skill": [skill_record],
                                "frozen_manifest": {"path": manifest.name, "sha256": digest(manifest)},
                                "approved_inspector": {"path": tool.name, "sha256": digest(tool)}}
        write(result, handoff)
        receipt = self.run_cli("check-handoff", "fixture-1", result, digest(result))
        self.assertEqual(receipt["verified_files"], 5)
        compact = {"root":"approved_input","path":skill.name,"sha256":digest(skill)}
        handoff["toolchain"]["frozen_skill"] = compact
        write(result,handoff)
        self.assertIn("Invalid root",self.run_cli("check-handoff","fixture-1",result,digest(result),code=2))
        compact["root"] = "frozen_skill"
        write(result,handoff)
        self.assertEqual(self.run_cli("check-handoff","fixture-1",result,digest(result))["verified_files"],5)
        compact["bytes"] = skill.stat().st_size+1
        write(result,handoff)
        self.assertIn("Handoff runtime file differs",self.run_cli("check-handoff","fixture-1",result,digest(result),code=2))
        del compact["bytes"]
        write(result,handoff)
        write(skill, {"frozen": False})
        error = self.run_cli("check-handoff", "fixture-1", result, digest(result), code=2)
        self.assertIn("Handoff artifact differs", error)

    def test_explicit_ledger_owns_frozen_runtime_during_handoff_and_verification(self):
        sibling = self.ledger
        self.ledger = sibling.with_name("review-ledger.json")
        running = dict(self.first, stage="running", thread_id="fixture-thread")
        self.setup_ledger(running)
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        skill = write(self.root/"active"/"driver.json", {"source": "selected ledger"})
        stale = write(self.root/"stale"/skill.name, {"source": "neighboring ledger"})
        versions = []
        for entry in (skill, stale):
            record = {"path": entry.name, "sha256": digest(entry), "bytes": entry.stat().st_size}
            manifest = write(entry.parent/"manifest.json", {"files": [record]})
            versions.append({"static_frozen_path": str(entry.parent), "static_manifest_path": str(manifest),
                             "static_manifest_sha256": digest(manifest)})
        write(sibling, ledger | {"skill_versions": versions[1]})
        neighbor_bytes = sibling.read_bytes()
        write(self.ledger, ledger | {"skill_versions": versions[0]})
        result = Path(self.first["attempt_directory"])/"case-result.json"
        handoff = json.loads(result.read_text(encoding="utf-8"))
        handoff["dependencies"] = [{"root": "frozen_skill", "path": skill.name, "sha256": digest(skill)}]
        handoff["toolchain"] = {"frozen_skill": handoff["dependencies"][0]}
        write(result, handoff)
        self.assertEqual(self.run_cli("check-handoff", "fixture-1", result, digest(result))["verified_files"], 3)
        del handoff["toolchain"]
        handoff["dependencies"][0]["sha256"] = digest(stale)
        write(result, handoff)
        self.assertIn("frozen skill manifest", self.run_cli("check-handoff", "fixture-1", result, digest(result), code=2))
        handoff["dependencies"][0]["sha256"] = digest(skill)
        write(result, handoff)
        self.run_cli("record-verification", "fixture-1", self.proof(self.first))
        self.assertEqual(sibling.read_bytes(), neighbor_bytes)
        self.assertEqual(json.loads(self.ledger.read_text(encoding="utf-8"))["cases"][0]["stage"], "verified")

    def test_dispatch_intent_is_exclusive_and_recoverable(self):
        self.setup_ledger(self.first)
        command = self.command("begin-dispatch", "fixture-1")
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as first:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as second:
                first.communicate(timeout=8)
                second.communicate(timeout=8)
                self.assertEqual(sorted((first.returncode, second.returncode)), [0, 2])
        self.assertEqual(self.run_cli("next")["action"], "reconcile_dispatch")
        result = self.run_cli("record-thread", "fixture-1", "--client-thread-id", "pending-fixture")
        self.assertEqual(result["action"], "await_session")
        result = self.run_cli("record-thread", "fixture-1", "--thread-id", "fixture-thread", "--host-id", "local")
        self.assertEqual((result["action"], result["thread_id"]), ("wait_or_verify", "fixture-thread"))

    def test_changed_input_blocks_dispatch(self):
        self.setup_ledger(self.first)
        (Path(self.first["input_directory"]) / "part.step").write_bytes(b"changed candidate")
        self.assertIn("Approved input differs", self.run_cli("begin-dispatch", "fixture-1", code=2))
        self.assertEqual(self.run_cli("next")["action"], "dispatch")

    def test_strict_input_allowlist_checks_inventory_and_digest(self):
        inputs = Path(self.first["input_directory"])
        nested = inputs / "assets" / "material.txt"
        nested.parent.mkdir()
        nested.write_bytes(b"parameters")
        manifest_path = inputs / "input-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"].append({"path": "assets/material.txt", "bytes": 10, "sha256": digest(nested)})
        write(manifest_path, manifest)
        self.first.update(allowed_input_paths=["part.step", "assets/material.txt"],
                          input_manifest_sha256=digest(manifest_path))
        self.setup_ledger(self.first)
        task = self.first["task_id"]
        accepted = self.run_cli("check-inputs", task)
        self.assertTrue(accepted["exact_allowlist"])
        self.assertEqual(accepted["file_count"], 2)

        for name in ("extra.txt", "scoring"):
            path = inputs / name
            if name == "scoring":
                path.mkdir()
            else:
                path.write_text("staged accidentally", encoding="utf-8")
            with self.subTest(name=name):
                self.assertIn("Unapproved path", self.run_cli("begin-dispatch", task, code=2))
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
        nested.write_bytes(b"wrong data")
        self.assertIn("Approved input differs", self.run_cli("check-inputs", task, code=2))

        self.first["allowed_input_paths"].remove("assets/material.txt")
        self.setup_ledger(self.first)
        self.assertIn("manifest differs from the approved path list", self.run_cli("check-inputs", task, code=2))

    def test_strict_input_rejects_an_alias_even_when_bytes_match(self):
        inputs = Path(self.first["input_directory"])
        source = inputs / "part.step"
        other = inputs.parent / "data"
        other.mkdir()
        source.rename(other / source.name)
        alias = inputs / "geometry"
        if os.name == "nt":
            from _winapi import CreateJunction

            CreateJunction(str(other), str(alias))
        else:
            alias.symlink_to(other, target_is_directory=True)
        name = f"geometry/{source.name}"
        manifest = write(inputs / "input-manifest.json", {
            "task_id": self.first["task_id"],
            "files": [{"path": name, "bytes": (other / source.name).stat().st_size,
                       "sha256": digest(other / source.name)}],
        })
        self.first.update(allowed_input_paths=[name], input_manifest_sha256=digest(manifest))
        self.setup_ledger(self.first)
        self.assertIn("linked path", self.run_cli("check-inputs", self.first["task_id"], code=2))

    def test_timed_handoff_uses_the_last_complete_predeadline_pair(self):
        task = self.first["task_id"]
        attempt = Path(self.first["attempt_directory"])
        (attempt / "case-result.json").unlink()
        self.first.update(allowed_input_paths=["part.step"], answer_timeout_s=60, answer_units={"x": "mm"})
        self.setup_ledger(self.first)
        self.run_cli("begin-dispatch", task)
        self.run_cli("record-thread", task, "--thread-id", "fixture-thread", "--host-id", "host")
        started = self.run_cli("start-answer-clock", task)
        clock_path = attempt / "answer-clock.json"
        clock_hash = digest(clock_path)
        self.assertEqual(started["answer_clock_sha256"], clock_hash)
        self.assertEqual(self.run_cli("start-answer-clock", task)["answer_clock_sha256"], clock_hash)

        report = attempt / "report-draft.md"
        publish = [sys.executable, "-X", "utf8", "-B", str(TOOL.with_name("answer_checkpoint.py")), str(attempt)]
        for index in (1, 2, 3):
            with self.subTest(revision=index):
                values = {"x": index} if index < 3 else {"unapproved_key": index}
                draft = write(attempt / "answer-draft.json", {"task": task, "software": "fixture", "quantities": values})
                report.write_text(f"revision {index}", encoding="utf-8")
                process = subprocess.run([*publish, "--answer", str(draft), "--report", str(report)],
                                         capture_output=True, encoding="utf-8", timeout=20)
                self.assertEqual(process.returncode, 0 if index < 3 else 2, process.stderr)

        clock = json.loads(clock_path.read_text(encoding="utf-8"))
        deadline = clock["deadline_monotonic_ns"]
        late_answer = json.dumps({"task": task, "software": "fixture", "quantities": {"x": 4}}).encode("utf-8")
        # Replacing output at the boundary can leave live files without a completed checkpoint.
        with patch("answer_checkpoint.time.monotonic_ns", side_effect=[deadline - 1, deadline]):
            with self.assertRaises(TimeoutError):
                publish_checkpoint(attempt, late_answer, b"late revision")
        self.assertEqual((attempt / "answer.json").read_bytes(), late_answer)

        draft_name = write(attempt / "handoff-draft.json", {"artifacts": []}).name
        self.run_cli("seal-handoff", task, draft_name, code=2)
        self.run_cli("begin-review", task, "--thread-id", "fixture-thread", "--blind-turn-id", "terminal", code=2)
        terminal = {"schema_version": 1, "task_id": task, "attempt": 1, "case_thread_id": "fixture-thread",
                    "blind_turn_id": "terminal", "clock_sha256": clock_hash, "status": "timed_out",
                    "process_tree_stopped": False}
        path = write(attempt / "terminal.json", terminal)
        seal = ["seal-handoff", task, draft_name, "--terminal-receipt", path.name]
        self.assertIn("stopped process tree", self.run_cli(*seal, code=2))
        write(path, terminal | {"process_tree_stopped": True})
        receipt = self.run_cli(*seal)
        sealed = json.loads(Path(receipt["path"]).read_text(encoding="utf-8"))["timed_answer"]
        answer, paired_report = (attempt / sealed[role]["path"] for role in ("answer", "report"))
        self.assertEqual(json.loads(answer.read_bytes())["quantities"], {"x": 2})
        self.assertEqual(paired_report.read_text(encoding="utf-8"), "revision 2")
        check = ["check-handoff", task, receipt["path"], receipt["sha256"]]
        self.assertEqual(self.run_cli(*check)["blind_turn_id"], "terminal")
        self.run_cli("record-verification", task, self.proof(self.first))
        review = ["begin-review", task, "--thread-id", "fixture-thread", "--blind-turn-id"]
        self.run_cli(*review, "another-turn", code=2)
        self.assertEqual(self.run_cli(*review, "terminal")["stage"], "review_dispatching")
        with self.assertRaisesRegex(ValueError, "sealed"):
            publish_checkpoint(attempt, late_answer)
        paired_report.write_text("damaged after seal", encoding="utf-8")
        self.assertIn("Checkpoint report differs", self.run_cli(*check, code=2))

    @unittest.skipUnless(os.name == "nt", "Windows file sharing semantics")
    def test_answer_writer_retries_a_windows_report_sharing_violation(self):
        attempt = Path(self.first["attempt_directory"])
        (attempt / "case-result.json").unlink()
        self.first.update(stage="running", answer_timeout_s=60, thread_id="fixture-thread")
        self.setup_ledger(self.first)
        self.run_cli("start-answer-clock", self.first["task_id"])
        report = attempt / "report.md"
        report.write_bytes(b"previous preview")
        answer = json.dumps({"task": self.first["task_id"], "software": "fixture", "quantities": {"x": 1}}).encode()
        with report.open("rb") as reader:
            with patch("benchmark_files.time.sleep", side_effect=lambda _: reader.close()) as retry:
                published = publish_checkpoint(attempt, answer, b"completed report")
        retry.assert_called_once()
        snapshot_report = (attempt / published["path"]).with_name("report.md")
        self.assertEqual(snapshot_report.read_bytes(), b"completed report")
        self.assertEqual(report.read_bytes(), b"completed report")

    def test_decisive_scores_require_positive_physical_evidence(self):
        case = self.scored_case()
        receipt = Path(case["verification"])
        proof = json.loads(receipt.read_text(encoding="utf-8"))
        for flag in (None, False, "unknown"):
            with self.subTest(flag=flag):
                if flag is None:
                    proof.pop("physical_checks_passed", None)
                else:
                    proof["physical_checks_passed"] = flag
                write(receipt, proof)
                pending = dict(self.first, stage="review_complete", verification=str(receipt),
                               verification_sha256=digest(receipt))
                self.setup_ledger(pending)
                met = self.score(self.first, receipt)
                self.assertIn("requires an indeterminate score",
                              self.run_cli("record-score", self.first["task_id"], met, code=2))
                uncertain = self.score(self.first, receipt, numerical_status="indeterminate")
                self.run_cli("record-score", self.first["task_id"], uncertain)

    def test_record_score_rejects_incomplete_or_inconsistent_receipts_atomically(self):
        receipt = self.proof(self.first)
        case = dict(self.first, stage="review_complete", verification=str(receipt), verification_sha256=digest(receipt))
        self.setup_ledger(case)
        original = self.ledger.read_bytes()
        good = self.score(case, receipt)
        report = json.loads(good.read_bytes())
        tip = report["metrics"]["tip"]
        for name, changed in (
            ("only a self-reported pass", {k: report[k] for k in (
                "task_id", "numerical_status", "independent_verification", "independent_verification_sha256")}),
            ("reference missing", {k: v for k, v in report.items() if k != "reference_sha256"}),
            ("reference digest malformed", dict(report, reference_sha256="not a digest")),
            ("unsupported version", dict(report, schema_version=2)),
            ("missing tolerance", dict(report, metrics={"tip": {k: v for k, v in tip.items() if k != "relative_tolerance"}})),
            ("metric label contradicts arithmetic", dict(report, metrics={"tip": dict(tip, value=.5, numerical_status="met")})),
            ("aggregate contradicts arithmetic", dict(report, numerical_status="unmet")),
            ("seal digest differs", dict(report, case_result_sha256="f" * 64)),
        ):
            with self.subTest(name=name):
                self.run_cli("record-score", case["task_id"], write(good, changed), code=2)
                self.assertEqual(self.ledger.read_bytes(), original)
        outcome = self.run_cli("record-score", case["task_id"], write(good, report))
        self.assertEqual(outcome["action"], "consolidate")

    def test_record_score_recomputes_the_grade_compare_metrics_receipt(self):
        receipt = self.proof(self.first)
        proof = json.loads(receipt.read_bytes())
        scope = dict(model=dict(sha256="a" * 64, configuration="default", representation="solid"),
                     load_case=dict(analysis_type="linear_static", result_step=1, material="steel",
                                    loads=["-16 N"], restraints=["fixed left"], connections=[]),
                     metric=dict(quantity="displacement", component="Z", aggregation="min", sampling="nodal",
                                 frame="model_global", region="tip", surface="whole", value_mode="signed", unit="mm"))
        write(receipt, dict(proof, observations={"tip": dict(scope, value=-1.65, numerically_valid=True)}))
        reference = write(self.root / "reference.json", dict(schema_version=1, task_id=self.first["task_id"],
                          metrics={"tip": dict(scope, value=-1.64, source="approved published displacement",
                          tolerance=dict(unit="mm", absolute=0.02, relative=0, source="published tolerance"))}))
        comparison = self.root / "comparison.json"
        grade = TOOL.parents[3] / "evaluation/grade.py"
        done = subprocess.run([sys.executable, "-B", grade, "compare-metrics", "--verification", receipt,
                               "--verification-sha256", digest(receipt), "--reference", reference,
                               "--reference-sha256", digest(reference), "--output", comparison],
                              capture_output=True, encoding="utf-8", timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(comparison.read_bytes())
        case = dict(self.first, stage="review_complete", verification=str(receipt), verification_sha256=digest(receipt))
        self.setup_ledger(case)
        row = report["metrics"]["tip"]
        for key, modified in (("observation", dict(row["observation"], value=-0.8)),
                              ("comparison", dict(row["comparison"], allowed_difference=3))):
            self.run_cli("record-score", case["task_id"], write(comparison,
                         dict(report, metrics={"tip": dict(row, **{key: modified})})), code=2)
        self.run_cli("record-score", case["task_id"], write(comparison, report))

    def test_applied_improvements_need_a_successful_check(self):
        self.setup_ledger(self.scored_case())
        changed = write(self.root / "changed.json", {"generic": True})
        amended = {"decision": "applied", "reason": "Handle an interrupted handoff.", "files": [str(changed)]}
        self.run_cli("record-consolidation", "fixture-1", self.assessment(code=amended), code=2)
        self.run_cli("record-consolidation", "fixture-1", self.assessment(
            code=amended, checks=[{"command": "fixture regression", "exit_code": 0}],
        ))
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        saved = ledger["cases"][0]["consolidation"]["code"]["files"][0]
        self.assertEqual(saved["sha256"], digest(changed))
        self.assertEqual(ledger["cases"][0]["consolidation"]["reuse"],{"status":"case_only"})

    def test_cross_part_reuse_binds_distinct_cad_verdict_and_implementation(self):
        self.setup_ledger(self.scored_case())
        changed = write(self.root/"implementation.json",{"selector":"CAD ID"})
        side = Path(self.second["input_directory"])/"part.step"
        model = {"path":str(side),"sha256":digest(side)}
        verification = self.proof(self.second)
        verification_data = dict(json.loads(verification.read_bytes()), approved_model_sha256=digest(side))
        write(verification, verification_data)
        comparison = self.score(self.second,verification)
        proof = dict(schema_version=1,task_id=self.second["task_id"],approved_model=model,inputs_verified=True,
                     native_reopen_verified=True,numerical_status="met",
                     verification={"path":str(verification),"sha256":digest(verification)},
                     comparison={"path":str(comparison),"sha256":digest(comparison)},
                     implementation=[{"path":str(changed),"sha256":digest(changed)}])
        report = self.root/"regression.json"

        def consolidate(expected=0):
            write(report,proof)
            return self.run_cli("record-consolidation","fixture-1",self.assessment(
                code={"decision":"applied","reason":"Region binding handles arbitrary coordinates.","files":[str(changed)]},
                checks=[{"command":"repeatable simulation","exit_code":0}],
                part_regressions=[{"path":str(report),"sha256":digest(report)}]),code=expected)

        self.assertIn("different approved CAD",consolidate(2))
        side.write_bytes(b"second approved geometry")
        model["sha256"] = digest(side)
        self.assertIn("verification does not establish",consolidate(2))
        write(verification, dict(verification_data, approved_model_sha256=digest(side)))
        proof["verification"]["sha256"] = digest(verification)
        self.assertIn("case's independent verification",consolidate(2))
        self.score(self.second,verification)
        proof["comparison"]["sha256"] = digest(comparison)
        self.assertIn("Provide geometry receipts",consolidate(2))

        def measured_geometry(name, cad_hash, volume, area):
            receipt = write(self.root/name,{"geometry_identity":dict(schema_version=1,cad_sha256=cad_hash,
                            solid_volume_mm3=volume,surface_area_mm2=area)})
            return {"path":str(receipt),"sha256":digest(receipt)}

        first = Path(self.first["input_directory"])/"part.step"
        proof["geometry"] = {
            "reviewed":[measured_geometry("reviewed-geometry.json",digest(first),1000,600)],
            "regression":measured_geometry("regression-geometry.json",digest(side),1000,600),
        }
        self.assertIn("does not establish a different part",consolidate(2))
        proof["geometry"]["regression"] = measured_geometry("regression-geometry.json",digest(side),1200,680)
        consolidate()
        ledger = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertEqual(ledger["cases"][0]["consolidation"]["reuse"]["status"],"cross_part_verified")


if __name__ == "__main__":
    unittest.main()
