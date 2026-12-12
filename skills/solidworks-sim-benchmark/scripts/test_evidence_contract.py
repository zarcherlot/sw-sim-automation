"""Coordinator-controlled values, dimensions, scope and complete key sets."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from batch_state import checked_score
from comparison_evidence import flat_metric_status, validate_comparison
from point_reference import point_comparison


def point():
    scope = dict(model=dict(sha256="a"*64, configuration="work", representation="solid"),
                 load_case=dict(analysis_type="linear_static", result_step=1, material="steel",
                                loads=["unit force"], restraints=["fixed"], connections=[]),
                 metric=dict(quantity="displacement", component="X", aggregation="point", sampling="nodal",
                             frame="global", region="tip", surface="outer", value_mode="signed", unit="mm"))
    return (dict(copy.deepcopy(scope), value=99., numerically_valid=True),
            dict(scope, value=1., source="independent fixture",
                 tolerance=dict(unit="mm", absolute=.01, relative=0, source="protocol")))


class Contract(unittest.TestCase):
    def test_scope(self):
        for kind, extra, ok in [
                ("瞬态热分析", {}, False), ("瞬态热分析", dict(time_s=1, time_origin="start"), True),
                ("线性静力", dict(material=[]), False), ("static", dict(material={}), False),
                ("未知", {}, False), ("谐响应", dict(frequency_Hz=20), False),
                ("harmonic", dict(frequency_Hz=20, response_convention="complex"), True),
                ("random", {}, False), ("随机振动", dict(frequency_band_Hz=[0, 25], spectrum="one_sided_PSD"), True),
                ("modal", dict(analysis_subtype="unrecognized"), False)]:
            obs, ref = point()
            for side in (obs, ref):
                side["load_case"].update(analysis_type=kind, **extra)
                if "热" in kind:
                    side["metric"].update(quantity="temperature", component="T", unit="K")
            if "热" in kind:
                ref["tolerance"]["unit"] = "K"
            with self.subTest(kind=kind, extra=extra):
                self.assertEqual(point_comparison(obs, ref)["compliance"], "unmet" if ok else "indeterminate")
        obs, ref = point()
        ref["load_case"]["analysis_type"] = "线性静力分析"
        self.assertEqual(point_comparison(obs, ref)["compliance"], "unmet")
        for side in (obs, ref):
            side["metric"]["quantity"] = "unregistered"
        self.assertEqual(point_comparison(obs, ref)["compliance"], "indeterminate")

    def test_missing_trust_root_and_extra_units(self):
        obs, ref = point()
        for left, right in ((dict(obs, unit="m"), ref), (obs, dict(ref, unit="m"))):
            self.assertEqual(point_comparison(left, right)["compliance"], "indeterminate")
        report = dict(numerical_status="met", reference_sha256="a"*64,
                      metrics={"x":dict(unit="mm", value=1, reference_value=1, absolute_tolerance=.001)})
        with self.assertRaises(ValueError):
            validate_comparison(report)
        self.assertEqual(validate_comparison(report, archive=True)[0], "met")

    def test_flat_units_and_aliases(self):
        base = dict(unit="mm", value=1., reference={"value":1., "unit":"m"}, absolute_tolerance=.01)
        self.assertEqual(flat_metric_status(base, True, True), "unmet")
        for row in [dict(base, reference_unit="mm"), dict(base, native_value=42),
                    dict(base, reference_value=2), dict(base, tol=dict(kind="abs", value=.11))]:
            with self.assertRaises(ValueError):
                flat_metric_status(row, True, True)

    def test_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            def put(name, data):
                file = root / name
                file.parent.mkdir(exist_ok=True)
                file.write_text(json.dumps(data), encoding="utf8")
                return hashlib.sha256(file.read_bytes()).hexdigest()
            obs, ref = point()
            seal = put("attempt/seal", dict(status="sealed", task_id="test", input_manifest_sha256="a"*64))
            common = dict(task_id="test", schema_version=1, physical_checks_passed=True,
                          case_result="attempt/seal", case_result_sha256=seal)
            proof = put("proof", dict(common, observations={"x":obs}, inputs_verified=True, native_reopen_verified=True))
            package = dict(task_id="test", schema_version=1, metrics={"x":ref})
            digest = put("reference", package)
            case = dict(task_id="test", verification="proof", verification_sha256=proof,
                        reference_package=dict(path="reference", sha256=digest))
            flat = dict(unit="mm", value=99., reference_value=1., absolute_tolerance=.01)
            good = point_comparison(obs, ref)
            def check(metrics, status="unmet", sha=digest):
                put("comparison", dict(common, ok=True, independent_verification="proof", numerical_status=status,
                                       independent_verification_sha256=proof, reference_sha256=sha, metrics=metrics))
                return checked_score(root, case, "comparison")[2]
            self.assertEqual(check({"x":good}), "unmet")
            self.assertEqual(check({"x":flat}), "unmet")
            for rows in [{}, {"z":flat}, {"x":flat,"z":flat}, {"x":good, "y":flat},
                         {"x":dict(flat, value=98)}, {"x":dict(flat, absolute_tolerance=1)},
                         {"x":dict(flat, reference_value=3)}, {"x":dict(good, value=0)},
                         {"x":point_comparison(obs, dict(ref, value=3))}]:
                with self.subTest(rows=rows), self.assertRaises(ValueError):
                    check(rows)
            with self.assertRaises(ValueError):
                check({"x":point_comparison(obs, dict(ref, value=99))}, "met")
            with self.assertRaises(ValueError):
                check({"x":good}, sha="b"*64)
            put("reference", dict(package, task_id="new"))
            with self.assertRaises(ValueError):
                check({"x":good})
            del case["reference_package"]
            with self.assertRaises(ValueError):
                check({"x":good})
