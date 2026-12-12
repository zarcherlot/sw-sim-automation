"""Regional comparison controls, independent of the native offline verifier fixtures."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import assembly_convergence as gate


def plan():
    return dict(schema="assembly-convergence-v1", frame="model_global",
                region=dict(min_mm=[-.1, -.1, -.1], max_mm=[1.1, .1, .1]),
                stress=dict(measure="nodal_von_mises_max", unit="MPa", max_relative_change=.02, max_drift_mm=.05),
                displacement=dict(measure="nodal_resultant_max", unit="mm", max_relative_change=.02, max_drift_mm=.05),
                mesh_scales=[1.2, .85, .65], levels=[0, 1, 2])


def archive(i):
    scale = plan()["mesh_scales"][i]
    n = 4+i
    return {
        "request": dict(model="plate", study=str(i), mesh_scale=scale, create={"force": 10}),
        "mesh.json": dict(nodes=n, elements=10+i, scale=scale, size_m=.005*scale, quality=1, mesher=2),
        "mesh-basis.json": dict(controls=0),
        "solver.json": dict(sw_version="34", simulation_version="1"),
        "definition-work.json": dict(definition=dict(study=str(i), contact=True)),
        "reopened/result.json": dict(frame="model_global", result_step=1, cwr_sha256=str(i)),
        "reopened/face-node-groups.json": dict(selection_node_sets=[
            dict(item="load", component="base", selection_index=0, ids=list(range(1, n)))]),
        "reopened/nodes.csv": "id,x_mm,y_mm,z_mm\n"+f"{n},5,0,0\n" +
            "".join(f"{j},{(j-1)/(n-2)},0,0\n" for j in range(1, n)),
        "reopened/displacements.csv": "id,ux_mm,uy_mm,uz_mm\n"+f"1,3,0,-4\n{n},70,70,70\n" +
            "".join(f"{j},0,0,0\n" for j in reversed(range(2, n))),
        "reopened/equivalent-stress.csv": "id,von_MPa\n"+f"1,{10+.1*i}\n{n},99\n" +
            "".join(f"{j},1\n" for j in range(2, n))
    }


class ConvergenceChecks(unittest.TestCase):
    def setUp(self):
        self.request = plan()
        self.sources = [archive(i) for i in range(3)]
        def load(i):
            data = deepcopy(self.sources[i])
            def read(name):
                x = data[name]
                return (x if isinstance(x, str) else json.dumps(x)).encode()
            return data["request"], {"cwr_sha256": str(i)}, read
        mock = patch.object(gate, "_archive", side_effect=load)
        mock.start()
        self.addCleanup(mock.stop)

    def check(self):
        return gate.evaluate(self.request)

    def test_stable_peaks_ignore_large_values_outside_region_and_csv_order(self):
        result = self.check()
        self.assertTrue(result["converged"])
        self.assertEqual(result["levels"][2]["displacement"]["value"], 5)
        self.assertAlmostEqual(result["stress"]["transitions"][1]["relative_change"], .1/10.1)
        face = dict(item="load", component="base", selection_index=0)
        self.request["region"] = dict(face_group=face)
        self.assertTrue(self.check()["converged"])
        face["component"] = "other"
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.check()

    def test_moving_peak_or_new_remote_tie(self):
        key = "reopened/equivalent-stress.csv"
        for stress in ["10.2", "10.3"]:
            self.sources[2][key] = archive(2)[key].replace("5,1\n", f"5,{stress}\n")
            report = self.check()
            self.assertFalse(report["converged"])
            self.assertEqual(report["stress"]["reasons"], ["hotspot_drift_at_0.65"])
            self.assertTrue(report["displacement"]["converged"])

    def test_first_transition_and_independent_failure(self):
        for key, original, changed, field in [
            ("equivalent-stress", "1,10.0", "1,12", "stress"),
            ("displacements", "1,3,0,-4", "1,3,0,-6", "displacement")
        ]:
            table = "reopened/"+key+".csv"
            self.sources[0][table] = archive(0)[table].replace(original, changed)
            report = self.check()
            self.assertFalse(report["converged"])
            self.assertEqual(report[field]["reasons"], ["change_at_0.85"])
            self.assertTrue(report[({"stress", "displacement"}-{field}).pop()]["converged"])
            self.sources[0] = archive(0)

    def test_changed_case_settings_or_refinement(self):
        for case, key, value in [("request", "create", {"force": -10}),
                                 ("definition-work.json", "definition", dict(study="1", contact=False)),
                                 ("mesh-basis.json", "controls", 1), ("mesh.json", "size_m", 1.)]:
            self.sources[1][case][key] = value
            report = self.check()
            self.assertFalse(report["converged"])
            self.assertFalse(report["stress"]["transitions"])
            self.sources[1] = archive(1)
        for data in self.sources:
            data["request"].pop("create")
        self.assertFalse(self.check()["converged"])  # Different saved studies cannot be relabelled.

    def test_missing_levels_wrong_dimensions_and_units(self):
        self.request["levels"][1] = None
        self.assertIn("missing_level_0.85", self.check()["reasons"])
        self.request = plan()
        self.request["levels"].pop()
        self.request["mesh_scales"].pop()
        self.assertFalse(self.check()["displacement"]["converged"])
        for field, bad in [("unit", "Pa"), ("measure", "element_max"), ("max_drift_mm", True),
                           ("max_relative_change", float("nan"))]:
            self.request = plan()
            self.request["stress"][field] = bad
            with self.assertRaises(ValueError):
                self.check()
        self.request = plan()
        self.sources[0]["reopened/nodes.csv"] = "id,x_m,y_m,z_m\n"
        with self.assertRaisesRegex(ValueError, "units"):
            self.check()
