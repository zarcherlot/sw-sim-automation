"""Strict input and section controls for the reduced-order boom model."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

import numpy as np
from numpy.testing import assert_allclose

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from machine_case import evaluate, unique_fields
from member_response import box_cantilever


def case():
    eye = dict(base_mm=[0, 0, -500], local_eye_mm=[2000, 0, 0], bore_mm=50, rod_mm=25,
               cap_MPa=2, rod_MPa=1, unsupported_length_mm=600, effective_length_factor=1, young_MPa=205000)
    force = dict(point_mm=[2000, 5, 0], force_N=[0, 0, -500], local_moment_Nmm=[10, 20, 30])
    pose = dict(name="A", rotation=np.eye(3).tolist(), translation_mm=[100, 0, 200],
                forces=[force, deepcopy(force)], cylinder=eye)
    section = dict(length_mm=2000, width_mm=140, height_mm=220, wall_mm=6, young_MPa=205000,
                   poisson=.3, density_kg_m3=7850)
    return dict(schema="box-cantilever-v1", purpose="input controls", section=section,
                gravity_m_s2=[0, 0, -9.81], poses=[pose])


class RequestChecks(unittest.TestCase):
    def test_manifest_explains_support_wrench(self):
        request = case()
        initial = deepcopy(request)
        data = evaluate(request)
        self.assertEqual(request, initial)
        self.assertEqual(data["purpose"], request["purpose"])
        row = data["poses"]["A"]
        basis = row["load_basis"]
        self.assertEqual([a["source"] for a in basis["attachments"]], ["forces[0]", "forces[1]", "cylinder"])
        self.assertEqual((basis["force_count"], basis["cylinder_count"]), (2, 1))
        f = basis["weight_world_N"].copy()
        m = np.cross(basis["mass_center_world_mm"]-basis["root_world_mm"], f)
        for a in basis["attachments"]:
            f += a["force_world_N"]
            m += np.cross(a["point_world_mm"]-basis["root_world_mm"], a["force_world_N"])
            m += basis["local_to_world"] @ a["moment_local_Nmm"]
        assert_allclose(f, row["applied_N_world"])
        assert_allclose(m/1000, row["moment_Nm_about_support_world"])
        request["poses"][0]["forces"] = []
        self.assertEqual(evaluate(request)["poses"]["A"]["load_basis"]["force_count"], 0)

    def test_unknown_or_malformed_loads_are_fatal(self):
        for path, bad, message in [
            ((), {"support": "pinned"}, "support"), ((), {"units": "m"}, "units"),
            ((), {"poses": {}}, "poses"), ((), {"gravity_m_s2": [0, False, 0]}, "gravity"),
            (("section",), {"wall_m": .006}, "wall_m"), (("section",), {"young_MPa": "1"}, "young"),
            (("poses", 0), {"cylinders": []}, "cylinders"), (("poses", 0), {"forces": {}}, "forces"),
            (("poses", 0), {"cylinder": []}, "cylinder"), (("poses", 0), {"masses": []}, "masses"),
            (("poses", 0), {"translation_mm": ["1", 0, 1]}, "translation"),
            (("poses", 0), {"rotation": np.eye(3, dtype=bool).tolist()}, "rotation"),
            (("poses", 0, "forces", 1), {"force_kN": [1, 2, 3]}, "force_kN"),
            (("poses", 0, "forces", 0), {"point_mm": [1250, 0, 0]}, "point_mm"),
            (("poses", 0, "forces", 0), {"force_N": [1, 2]}, "force_N"),
            (("poses", 0, "forces", 0), {"local_moment_Nmm": [0, 1, np.inf]}, "moment"),
            (("poses", 0, "cylinder"), {"local_eye_mm": [1250, 0, 0]}, "local_eye"),
            (("poses", 0, "cylinder"), {"rod_MPa": True}, "rod_MPa"),
            (("poses", 0, "cylinder"), {"cap_Pa": 1}, "cap_Pa"),
            (("poses", 0, "cylinder"), {"base_mm": [0, np.nan, 0]}, "base_mm"),
        ]:
            request = case()
            obj = request
            for key in path:
                obj = obj[key]
            obj.update(bad)
            with self.subTest(path=path, message=message), self.assertRaisesRegex(ValueError, message):
                evaluate(request)
        with self.assertRaisesRegex(ValueError, "Duplicate input key"):
            json.loads('{"forces":[],"forces":[]}', object_pairs_hook=unique_fields)
        request = case()
        pose = request["poses"][0]
        del pose["cylinder"]
        pose["forces"] = []
        with self.assertRaisesRegex(ValueError, "forces"):
            evaluate(request)


class StressChecks(unittest.TestCase):
    def solve(self, f, m, q):
        return box_cantilever(2, .14, .22, .006, 205e9, .3, f, m, q)

    def test_root_cancellation(self):
        area = .14*.22-.128*.208
        q = area*7850*9.81
        result = self.solve([0, 0, q], [0, 0, 0], [0, 0, -q])
        expected = (q*2**2/8)*.11*12/(.14*.22**3-.128*.208**3)
        assert_allclose(result["root_extreme_axial_Pa"], 0, atol=1e-8)
        assert_allclose(result["extreme_axial_Pa"], expected)
        for label, sign in [("minimum", -1), ("maximum", 1)]:
            point = result["axial_stress"]["full_length"][label]
            assert_allclose([point["stress_Pa"], point["x_m"], point["z_m"]], [sign*expected, 1, -sign*.11])

    def test_combined_stress_against_section_cuts(self):
        # Direct cuts from the free-body wrench, including a tip-controlled axial case.
        a = .14*.22-.128*.208
        iy, iz = (.14*.22**3-.128*.208**3)/12, (.22*.14**3-.208*.128**3)/12
        s = np.linspace(0, 2, 20001)
        for f, m, w in [([21, 0, 0], [20, 0, 0], [-8, 0, 0]),
                        ([-1, 0, 0], [15, 4, -9], [0, 0, 0]),
                        ([50, 200, -150], [1, -21, 11], [-1000, -190, 170]),
                        ([0, 0, 0], [0, 0, 0], [0, 0, 0])]:
            result = self.solve(f, m, w)
            def cut(t, y, z):
                arm = np.stack([t, 0*t, 0*t], axis=-1)
                moment = m+np.cross(arm, f+np.expand_dims(t, -1)*np.asarray(w)/2)
                return (f[0]+t*w[0])/a+moment[..., 1]*z/iy-moment[..., 2]*y/iz
            ref = np.array([cut(s, y, z) for y in [-.07, .07] for z in [-.11, .11]])
            for where, values in [("root", ref[:, -1]), ("full_length", ref)]:
                stress = result["axial_stress"][where]
                for label, expected in [("minimum", values.min()), ("maximum", values.max())]:
                    p = stress[label]
                    self.assertTrue(0 <= p["x_m"] <= 2)
                    assert_allclose(p["stress_Pa"], expected, rtol=1e-8)
                    assert_allclose(p["stress_Pa"], cut(2-p["x_m"], p["y_m"], p["z_m"]))
                assert_allclose(stress["absolute_Pa"], abs(values).max(), rtol=1e-8)
