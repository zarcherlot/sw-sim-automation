import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import archive_replay as reader


class ArchiveReplayTests(unittest.TestCase):
    def test_verified_value_wins_and_false_display_stays_visible(self):
        self.proof = dict(task_id="component", inputs_verified=True, native_reopen_verified=True,
                          physical_checks_passed=True, open_outputs={"movement":32})
        self.report = dict(task_id="component", metrics={"movement":dict(value=1, unit="mm")})
        self.task = dict(task_id="component", outputs=[dict(key="movement", unit="mm", definition="signed")])
        self.reference = dict(task_id="component", references={"movement":dict(value=1, graded=True,
                                                                             tol=dict(kind="abs",value=.1))})
        def run():
            return list(reader.replay(self.proof,self.report,self.task,self.reference))[0]
        row = run()
        self.assertEqual(row["observed"],32)
        self.assertFalse(row["display_agrees"])
        self.assertEqual(row["recomputed"],"unmet")
        self.proof["physical_checks_passed"] = False
        self.assertEqual(run()["recomputed"], "indeterminate")
        self.report["metrics"]["movement"]["unit"] = "cm"
        with self.assertRaises(ValueError):
            run()
        self.report["metrics"]["movement"]["unit"] = "mm"
        self.task["outputs"].append(self.task["outputs"][0])
        with self.assertRaises(ValueError):
            run()

    def test_reject_duplicate_json_keys_and_foreign_paths(self):
        with self.assertRaises(ValueError):
            reader.decode('{"metrics":{"x":3,"x":4}}')
        with self.assertRaises(ValueError):
            reader.decode('{"value":NaN}')
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/"batch").mkdir()
            external = root/"outside.json"
            external.write_text('{"task_id":"boom"}',encoding="utf8")
            case = dict(task_id="boom",verification="../outside.json",verification_sha256=reader.sha(external))
            ledger = root/"batch"/"ledger.json"
            ledger.write_text(json.dumps(dict(cases=[case])),encoding="utf8")
            with self.assertRaisesRegex(ValueError,"foreign receipt"):
                reader.inputs(root,dict(ledger=str(ledger),task="boom",verification=str(external)))
