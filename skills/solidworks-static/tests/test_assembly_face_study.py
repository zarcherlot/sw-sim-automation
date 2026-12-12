"""Face measures must use topology and the approved instance, never a cloud of nearby nodes."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import assembly_face_study as study

FACE = dict(item="bearing face", component="bracket-1", selection_index=0)
RAW = dict(regional_nodes=6, stress=dict(xyz_mm=[[0., 1., 0.]]))


def fields():
    corners = np.array([[0., 0, 0], [1., 0, 0], [0, 1., 0], [0, 0, 1.]])
    points = np.vstack((corners, [.5*(corners[i]+corners[j]) for i, j in study._EDGE]))
    nodes = [3, 8, 12, 15, 31, 47, 52, 64, 91, 120]
    selected = nodes[:3]+nodes[4:7]
    def csv(header, lines):
        return (header+"\n"+"\n".join(",".join(map(str, row)) for row in lines)).encode()
    return {
        "reopened/nodes.csv": csv("id,x_mm,y_mm,z_mm", [(i, *p) for i, p in zip(nodes, points)]),
        "reopened/tet10.csv": csv("id,n1,n2,n3,n4,n5,n6,n7,n8,n9,n10", [[23, *nodes]]),
        "reopened/displacements.csv": csv("id,ux_mm,uy_mm,uz_mm", [(i, 3, -4, 0) for i in nodes[::-1]]),
        "reopened/equivalent-stress.csv": csv("id,von_MPa",
            [(i, 1+x+2*y+100*z) for i, (x, y, z) in zip(nodes, points)]),
        "reopened/face-node-groups.json": json.dumps(dict(selection_node_sets=[
            dict(FACE, area_mm2=.5, ids=selected), dict(FACE, component="bracket-2", area_mm2=.5, ids=selected)
        ])).encode()
    }


def surface(data=None):
    return study._surface((data or fields()).__getitem__, FACE, RAW)


class FaceStudy(unittest.TestCase):
    def test_interpolated_area_moments(self):
        r = surface()["summary"]
        self.assertAlmostEqual(r["tessellated_area_mm2"], .5)
        self.assertAlmostEqual(r["stress_area_mean_MPa"], 2.)
        self.assertAlmostEqual(r["stress_rms_MPa"], np.sqrt(25/6))
        self.assertAlmostEqual(r["displacement_rms_mm"], 5.)
        self.assertEqual(r["stress_peak_to_rim"]["min_mm"], 0.)

    def test_no_extrapolation_or_retriangulation(self):
        mesh = surface()
        q = np.array([[.2, .1, 0.], [.7, .7, 0.], [-.1, .3, 0.], [.5, .5, 0.]])
        keep, obs = study._interpolate(q, mesh, [0, 1])
        self.assertEqual(keep.tolist(), [True, False, False, True])
        np.testing.assert_allclose(obs[keep, 0], [1.4, 2.5])
        mesh["xyz"] = mesh["xyz"][:3]
        mesh["values"] = mesh["values"][:3]
        hit, _ = study._interpolate(np.array([[.33, .33, 0.]]), mesh, [0, 1])
        self.assertFalse(hit[0])

    def test_reversing_displacement_keeps_norm_but_not_vector_field(self):
        first, second = surface(), surface()
        for key in ("values", "fields"):
            second[key][..., 1:] *= -1
            second[key][..., 0] *= 1.1
        for s in study._compare(first, second):
            self.assertAlmostEqual(s["stress_relative_l2"], .1)
            self.assertAlmostEqual(s["displacement_relative_l2"], 2.)
            self.assertAlmostEqual(s["unmapped_fraction"], 0.)

    def test_missing_midside_or_duplicate_face(self):
        data = fields()
        key = "reopened/tet10.csv"
        second = data[key].splitlines()[-1].replace(b"23,", b"24,")
        for bad in [data[key].replace(b"31,47,52", b"31,47,64"), data[key]+b"\n"+second]:
            with self.assertRaisesRegex(ValueError, "Incomplete|duplicate"):
                surface(dict(data, **{key: bad}))

    def test_wrong_owner_nonplanarity_and_plane_change(self):
        data = fields()
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            study._surface(data.__getitem__, dict(FACE, component="missing"), RAW)
        key = "reopened/nodes.csv"
        data[key] = data[key].replace(b"31,0.5,0.0,0.0", b"31,0.5,0.0,0.05")
        with self.assertRaisesRegex(ValueError, "planar"):
            surface(data)
        shifted = surface()
        shifted["xyz"][:, :, 2] = 2.
        with self.assertRaisesRegex(ValueError, "plane changed"):
            study._compare(surface(), shifted)

    def test_partial_overlap_is_measured(self):
        moved = surface()
        moved["xyz"][:, :, 0] += .15
        for d in study._compare(surface(), moved):
            self.assertGreater(d["unmapped_fraction"], .15)

    def test_full_face_and_peak_gate_are_mandatory(self):
        plan = dict(schema="assembly-face-study-v1", limits=dict(relative_area_error=.01,
                    unmapped_fraction=.01, stress_relative_l2=.02, displacement_relative_l2=.02),
                    peak_plan=dict(schema="assembly-convergence-v1", frame="model_global",
                    stress=dict(measure="nodal_von_mises_max", unit="MPa", max_relative_change=.02, max_drift_mm=1.),
                    displacement=dict(measure="nodal_resultant_max", unit="mm", max_relative_change=.02, max_drift_mm=1.),
                    region=dict(face_group=FACE), mesh_scales=[1., .8, .6],
                    levels=[dict(manifest="a", manifest_sha256="h")]*3))
        invalid = dict(plan, peak_plan=dict(plan["peak_plan"], region=dict(min_mm=[0, 0, 0], max_mm=[1, 1, 1])))
        with self.assertRaisesRegex(ValueError, "complete"):
            study.evaluate(invalid)
        raw = dict(converged=False, levels=[RAW]*3, reasons=[])
        mesh = surface()
        with patch.object(study.peaks, "evaluate", return_value=raw), \
             patch.object(study.peaks, "_pinned", return_value=b'{"files":[]}'), \
             patch.object(study, "_surface", return_value=mesh):
            result = study.evaluate(plan)
            self.assertTrue(result["field_converged"])
            self.assertFalse(result["converged"])
            raw["converged"] = True
            self.assertTrue(study.evaluate(plan)["converged"])
            raw["reasons"] = ["different_definition"]
            with self.assertRaisesRegex(ValueError, "different_definition"):
                study.evaluate(plan)


if __name__ == "__main__":
    unittest.main()
