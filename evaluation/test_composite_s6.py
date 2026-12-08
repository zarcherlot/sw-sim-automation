import copy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "solidworks-static" / "scripts"))

from ccx_static_evidence import cells, digest, keyword_blocks
from composite_s6 import check_scale, prepare, section


MATERIAL = {"E1_Pa": 130e9, "E2_Pa": 9e9, "E3_Pa": 9e9, "nu12": .26, "nu13": 0., "nu23": 0.,
            "G12_Pa": 6e9, "G13_Pa": 6e9, "G23_Pa": 3e9}
PLIES = [{"thickness_mm": t, "angle_deg": angle} for t, angle in [(0.2, 45), (0.12, -30), (0.14, 0), (0.16, 90)]]


def dump(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")


def input_mesh(folder):
    """Two curved S6 triangles on a translated cylinder with its axis along global X."""
    origin = np.array([.3, -.08, .12])
    radius, length, sector = .2, .1, .21
    params = [(0, 0), (sector, 0), (sector, length), (0, length)]
    midpoint = {}
    elements = []
    for a, b, c in ((0, 1, 2), (0, 2, 3)):
        edges = []
        for key in (tuple(sorted((a, b))), tuple(sorted((b, c))), tuple(sorted((c, a)))):
            if key not in midpoint:
                midpoint[key] = len(params)
                params.append(tuple(np.mean([params[k] for k in key], axis=0)))
            edges.append(midpoint[key])
        elements.append([a, b, c, *edges])

    def point(theta, s):
        return origin + [s, radius*np.cos(theta), radius*np.sin(theta)]

    coords = np.array([point(*p) for p in params])
    nodes, elems = folder / "nodes.csv", folder / "elements.csv"
    with nodes.open("w", encoding="ascii") as stream:
        stream.write("id,x_m,y_m,z_m\n")
        for i, values in enumerate(coords, 1):
            stream.write(f"{i}," + ",".join(map(str, values)) + "\n")
    with elems.open("w", encoding="ascii") as stream:
        stream.write("id,n1,n2,n3,n4,n5,n6\n")
        for i, conn in enumerate(elements, 1):
            stream.write(",".join(map(str, [i, *(np.asarray(conn)+1)])) + "\n")
    return {"mesh": {"nodes": len(coords), "elements": len(elements), "element_slots": 6,
                     "nodes_sha256": digest(nodes), "elements_sha256": digest(elems)},
            "cylinder": {"axis_point_m": origin.tolist(), "axis_direction": [1, 0, 0], "radius_m": radius,
                         "zero_reference_point_m": point(0, length/2).tolist(), "zero_reference_tangent": [0, 0, -1],
                         "orientation_source": "known synthetic cylinder parameterization"},
            "shell_offset": 0, "plies_bottom_to_top": PLIES, "ply_angle_sense": 1,
            "engineering_constants": MATERIAL, "material_source": "test material", "ply_source": "test layout",
            "through_thickness_source": "test completion",
            "axial_load": {"loaded_station_m": 0, "opposite_station_m": length,
                           "loaded_arc_length_m": radius*sector, "opposite_arc_length_m": radius*sector,
                           "global_force_N": [2500, 0, 0], "source": "synthetic axial total"}}


def stub_results(folder, scale):
    (folder / "buckling.inp").write_text("*INCLUDE,INPUT=model.inc\n*BOUNDARY\nOPPOSITE,1,6\n*STEP\n*BUCKLE\n"
                                         "4\n*INCLUDE,INPUT=load.inc\n*END STEP\n", encoding="ascii")
    (folder / "buckling.stdout").write_text("Job finished\n", encoding="ascii")
    vals = [-4, 2.3, 5, 7]
    content = " B U C K L I N G   F A C T O R   O U T P U T\n MODE NO       BUCKLING\n\n"
    content += "".join(f" {k+1}    {x/scale:.10E}\n" for k, x in enumerate(vals))
    content += "\n -- subsequent data --\n"
    (folder / "buckling.dat").write_text(content, encoding="ascii")


class CompositeS6Test(unittest.TestCase):
    def test_order_and_normal_sign_affect_the_correct_abd_terms(self):
        _, order, d = section(PLIES, MATERIAL, 1)
        _, _, reversed_order = section(PLIES[::-1], MATERIAL, 1)
        _, _, mirrored = section(PLIES, MATERIAL, -1)
        self.assertEqual([angle for _, angle in order], [45, -30, 0, 90])
        self.assertGreater(np.max(np.abs(d["B_N"])), 1)
        np.testing.assert_allclose(d["A_N_per_mm"], reversed_order["A_N_per_mm"], atol=1e-8)
        np.testing.assert_allclose(d["B_N"], -np.asarray(reversed_order["B_N"]), atol=1e-8)
        np.testing.assert_allclose(d["D_N_mm"], reversed_order["D_N_mm"], atol=1e-8)
        self.assertAlmostEqual(d["D_N_mm"][0][2], -mirrored["D_N_mm"][0][2])
        self.assertNotEqual(d["D_N_mm"][0][2], 0.)

    def test_stacks_and_direction_preserved_on_translated_axis(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            spec = input_mesh(folder)
            path = folder / "request.json"
            dump(path, spec)
            summary = prepare(folder, path, folder / "transfer")
            self.assertEqual(summary["axis"]["zero_direction"], "circumferential")
            self.assertEqual(summary["axis"]["signed_zero_reference_tangent"], [0, 0, -1])
            self.assertGreater(summary["axis"]["min_outward_normal_cosine"], .999)
            np.testing.assert_allclose(summary["axial_load"]["assembled_force_N"], [2500, 0, 0], atol=1e-10)
            data = (folder / "transfer" / "model.inc").read_text(encoding="ascii").splitlines()
            layers = [rows for key, _, rows in keyword_blocks(data) if key == "SHELL SECTION"]
            self.assertEqual(len(layers), 2)
            for rows in layers:
                self.assertEqual([float(cells(row)[0]) for row in rows], [.20, .12, .14, .16])

            spec["axial_load"]["global_force_N"] = [-2500, 0, 0]
            dump(path, spec)
            with self.assertRaisesRegex(ValueError, "axial compression"):
                prepare(folder, path, folder / "tension")
            spec["axial_load"]["global_force_N"] = [2500, 0, 0]
            spec["cylinder"]["zero_reference_tangent"] = [-1, 0, 0]
            dump(path, spec)
            axial = prepare(folder, path, folder / "axial")
            self.assertEqual(axial["axis"]["zero_direction"], "axial")
            self.assertEqual(axial["axis"]["signed_zero_reference_tangent"], [-1, 0, 0])

    def test_scale_checks_ranks_and_the_actual_load_pattern(self):
        with TemporaryDirectory() as name:
            folder = Path(name)
            spec = input_mesh(folder)
            path = folder / "request.json"
            dump(path, spec)
            first, second = folder / "first", folder / "second"
            prepare(folder, path, first)
            scaled = copy.deepcopy(spec)
            scaled["axial_load"]["global_force_N"] = [500, 0, 0]
            dump(path, scaled)
            prepare(folder, path, second)
            stub_results(first, 1.)
            stub_results(second, .2)
            audit = check_scale(first, second, 3, 1e-6)
            self.assertTrue(audit["screening_met"])
            self.assertEqual([r["first_solver_mode"] for r in audit["ranks"]], [2, 3, 4])
            self.assertAlmostEqual(audit["force_scale"], .2)

            load = second / "load.inc"
            header, line1, line2, line3 = load.read_text(encoding="ascii").splitlines()
            a, b = cells(line1), cells(line2)
            a[2] = str(float(a[2]) + 1)
            b[2] = str(float(b[2]) - 1)
            load.write_text("\n".join([header, ",".join(a), ",".join(b), line3])+"\n", encoding="ascii")
            receipt = second / "transfer.json"
            evidence = json.loads(receipt.read_text(encoding="utf-8"))
            evidence["load_sha256"] = digest(load)
            dump(receipt, evidence)
            with self.assertRaisesRegex(ValueError, "not proportional"):
                check_scale(first, second, 3, 1e-6)


if __name__ == "__main__":
    unittest.main()
