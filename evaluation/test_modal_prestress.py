from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

try:
    import numpy as np
    from scipy import sparse
except ImportError:
    raise unittest.SkipTest("Prestressed modal regressions require NumPy and SciPy.")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from modal_ccx import digest, read, write
from modal_ccx_prestress import deck, read_matrix
from modal_prestress import linear_initial_stress, positive_factor, prepare


BASIS = {"plane_transform": [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1]}
POINTS = [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1], [.5, 0, 0],
          [.5, .5, 0], [0, .5, 0], [0, 0, .5], [.5, 0, .5], [0, .5, .5]]


def restraint(name, kind, selection, nodes, enabled):
    return {"Name": name, "Type": 2, "State": 0, "reference": BASIS,
            "selected": [{"geometry": selection, "nodes": nodes}],
            "parameters": {"kind": "restraint", "restraint_type": kind, "coordinate_type": 1,
                           "translation_enabled": enabled, "translation": [0, 0, 0],
                           "rotation_enabled": [False]*3, "rotation": [0, 0, 0]}}


def make_archive(directory, *, loaded=True):
    directory.mkdir()
    tables = directory/"mesh-reopened"
    tables.mkdir()
    nodes = tables/"nodes.csv"
    elements = tables/"elements.csv"
    nodes.write_text("id,x_m,y_m,z_m\n" + "\n".join(
        ",".join(map(str, (i, *p))) for i, p in enumerate(POINTS, 1)) + "\n", encoding="ascii")
    elements.write_text("id,c1,c2,c3,c4,c5,c6,c7,c8,c9,c10\n1,1,2,3,4,5,6,7,8,9,10\n", encoding="ascii")
    tables_live = directory/"mesh-live"
    tables_live.mkdir()
    (tables_live/"elements-native.csv").write_bytes(elements.read_bytes())
    (tables/"elements-native.csv").write_bytes(elements.read_bytes())
    part = directory/"test.sldprt"
    cwr = directory/"test-mode.CWR"
    part.write_bytes(b"pinned fixture")
    cwr.write_bytes(b"pinned mesh")

    face_x = {"kind": "face", "surface": "plane", "normal": [-1, 0, 0], "area_m2": .5,
              "box_m": [0, 0, 0, 0, 1, 1]}
    face_z = {"kind": "face", "surface": "plane", "normal": [0, 0, -1], "area_m2": .5,
              "box_m": [0, 0, 0, 1, 1, 0]}
    edge = {"kind": "edge", "ends_m": [[0, 0, 0], [1, 0, 0]], "length_m": 1.}
    boundaries = [restraint("x clamp", "swsRestraintTypeImmovable", face_x, [1, 3, 4, 7, 8, 10], [False]*3),
                  restraint("straight-edge guide", "swsRestraintTypeReferenceGeometry", edge, [1, 2, 5], [False, True, False])]
    if loaded:
        boundaries.append({"Name": "surface dead force", "Type": 3, "State": 0, "reference": BASIS,
                           "selected": [{"geometry": face_z, "nodes": [1, 2, 3, 5, 6, 7]}],
                           "parameters": {"kind": "force", "force_type": "swsForceTypeForceOrMoment",
                                          "unit": "swsForceUnitlbOrlbin", "nonuniform": False, "moments_enabled": [False]*3,
                                          "components_enabled": [False, False, True], "components": [0, 0, -100.]}})
    props = {name: {"value": value, "temperature_curve": False}
             for name, value in (("EX", 2e8), ("NUXY", .3), ("DENS", 1200.))}
    definition = {"study": "test-mode", "configuration": "Default", "analysis_type": 1, "mesh_type": 0,
                  "mesh_quality": 1, "materials": [{"material": {"model_type": 0, "properties_SI": props}}],
                  "solid_geometry": [{"box_m": [0, 0, 0, 1, 1, 1], "volume_m3": 1/6}],
                  "options": {"UseSoftSpring2": False, "ThermalResults": 0}, "boundaries": boundaries}
    live = directory/"definition.json"
    closed = directory/"definition-reopened-solid.json"
    write(live, definition)
    write(closed, definition)
    write(directory/"modal-run.json", {
        "study": "test-mode", "configuration": "Default", "mesh_scale": 1,
        "model": part.name, "model_sha256": digest(part), "cwr": cwr.name, "cwr_sha256": digest(cwr),
        "reopened": {"nodes": 10, "elements": 1, "nodes_sha256": digest(nodes), "elements_sha256": digest(elements)},
        "solid_prestress": {"live_definition_sha256": digest(live), "reopened_definition_sha256": digest(closed),
                            "full_live_elements_sha256": digest(tables_live/"elements-native.csv"),
                            "full_reopened_elements_sha256": digest(tables/"elements-native.csv"),
                            "native_results_present": False}
    })


def replace_both_definitions(native, definition):
    receipt_path = native/"modal-run.json"
    receipt = read(receipt_path)
    for kind, file in (("live", "definition.json"), ("reopened", "definition-reopened-solid.json")):
        write(native/file, definition)
        receipt["solid_prestress"][f"{kind}_definition_sha256"] = digest(native/file)
    write(receipt_path, receipt)
    return digest(receipt_path)


class PrestressTests(unittest.TestCase):
    def test_solid_edge_reconstruction_and_consistent_face_force(self):
        with TemporaryDirectory() as directory:
            native = Path(directory)/"native"
            make_archive(native)
            model = prepare(native, digest(native/"modal-run.json"))
            self.assertEqual(np.flatnonzero(model.fixed[:, 1]).tolist(), [0, 1, 2, 3, 4, 6, 7, 9])
            self.assertEqual(np.flatnonzero(model.load[:, 2]).tolist(), [4, 5, 6])
            force_z = -444.82216152605
            np.testing.assert_allclose(model.load.sum(axis=0), [0, 0, force_z])
            np.testing.assert_allclose(model.selections["forces"][0]["moment_N_m_about_origin"],
                                       [force_z/3, -force_z/3, 0])
            self.assertIn("*STEP,PERTURBATION\n*FREQUENCY,STORAGE=YES", deck(model, 3, False))
            self.assertIn("*FREQUENCY,SOLVER=MATRIXSTORAGE", deck(model, 3, True))

    def test_rejects_wrong_selected_nodes_and_tampered_native_files(self):
        with TemporaryDirectory() as directory:
            native = Path(directory)/"native"
            make_archive(native)
            receipt = digest(native/"modal-run.json")
            elements = native/"mesh-reopened/elements-native.csv"
            original = elements.read_bytes()
            elements.write_bytes(original + b"\n")
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                prepare(native, receipt)
            elements.write_bytes(original)
            definition = read(native/"definition.json")
            definition["boundaries"][1]["selected"][0]["nodes"] = [1, 2, 6]
            updated = replace_both_definitions(native, definition)
            with self.assertRaisesRegex(ValueError, "node set differs"):
                prepare(native, updated)
            with self.assertRaisesRegex(ValueError, "fingerprint"):
                prepare(native, receipt)

    def test_preload_mass_equilibrium_and_unloaded_eigenpairs(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            results = {}
            for loaded in (True, False):
                native = root/str(loaded)
                make_archive(native, loaded=loaded)
                model = prepare(native, digest(native/"modal-run.json"))
                result, vecs = linear_initial_stress(model, 3)
                self.assertAlmostEqual(result["mass_kg"], 200.)
                self.assertTrue(np.all(vecs[model.fixed.ravel()] == 0.))
                self.assertLess(max(row["relative_eigen_residual"] for row in result["spectrum"]), 1e-8)
                results[loaded] = result
                if not loaded:
                    self.assertNotIn("*STATIC", deck(model, 3, False))
            balance = results[True]["static"]
            self.assertLess(balance["force_residual_relative"], 1e-10)
            self.assertLess(balance["moment_residual_relative"], 1e-10)
            self.assertIsNone(results[False]["static"])
            self.assertNotAlmostEqual(results[True]["spectrum"][0]["frequency_Hz"],
                                      results[False]["spectrum"][0]["frequency_Hz"], places=6)

    def test_matrix_reader_preserves_signed_coupling_and_rejects_unstable_tangent(self):
        with TemporaryDirectory() as directory:
            file = Path(directory)/"tangent.sti"
            file.write_text("1 1 10\n1 2 -2\n2 2 4\n", encoding="ascii")
            K = read_matrix(file, 2)
            np.testing.assert_array_equal(K.toarray(), [[10, -2], [-2, 4]])
            _, proof = positive_factor(K)
            self.assertGreater(proof["minimum_positive_pivot"], 0)
            with self.assertRaisesRegex(ValueError, "positive symmetric LDL"):
                positive_factor(sparse.diags([1., -1.]))
            file.write_text("1 1 10\n1 2 -2\n1 2 -2\n2 2 4\n", encoding="ascii")
            with self.assertRaisesRegex(ValueError, "repeated matrix"):
                read_matrix(file, 2)


if __name__ == "__main__":
    unittest.main()
