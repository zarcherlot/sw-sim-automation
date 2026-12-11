"""Check thermal field provenance and fixture reaction attribution."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import numpy as np

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from thermoelastic_ccx import fixture_dofs, load_inputs, support_reactions


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ThermoelasticTransfer(unittest.TestCase):
    def test_repeated_and_adjacent_fixtures_count_each_node_direction_once(self):
        xyz = {1: np.array([0, 0, 0]), 2: np.array([1, 0, 0]),
               3: np.array([0, 1, 0]), 4: np.array([0, 0, 1])}
        mesh = {"boundaries": [dict(face={"surface": "plane"}, native_node_ids=nodes)
                              for nodes in ([1, 2, 3], [1, 2, 4])]}
        reactions = {1: [5, 6, 7], 2: [11, 12, 13], 3: [17, 18, 19], 4: [23, 24, 25]}
        control = [dict(face_index=0, directions=["X", "Y", "Z"]), dict(face_index=1, directions=["X"])]
        split_and_repeated = [dict(face_index=0, directions=["X"]), control[1],
                              dict(face_index=0, directions=["Y", "Z"]), control[1]]

        fixtures, fixed = fixture_dofs(mesh, xyz, control)
        repeated, fixed_repeated = fixture_dofs(mesh, xyz, split_and_repeated)
        self.assertEqual(fixed_repeated, fixed)
        self.assertEqual(len(fixed), 10)
        faces, shared = support_reactions(fixtures, reactions)
        self.assertEqual((faces, shared), support_reactions(repeated, reactions))
        self.assertEqual([row["force_N"] for row in faces], [[17, 36, 39], [23, 0, 0]])
        self.assertEqual([row["exclusive_DOFs"] for row in faces], [7, 1])
        self.assertEqual([row["shared_DOFs"] for row in faces], [2, 2])
        self.assertEqual(shared, [dict(face_indices=[0, 1], DOFs=2, force_N=[16, 0, 0])])
        np.testing.assert_array_equal(np.sum([row["force_N"] for row in faces + shared], axis=0), [56, 36, 39])

    def test_written_field_bound_to_mesh_and_thermal_request(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            nodes, elements = root / "nodes.csv", root / "tet10.csv"
            nodes.write_text("id,x_mm,y_mm,z_mm\n1,0,0,0\n2,10,0,0\n3,0,10,0\n4,0,0,10\n"
                             "5,5,0,0\n6,5,5,0\n7,0,5,0\n8,0,0,5\n9,5,0,5\n10,0,5,5\n", encoding="ascii")
            elements.write_text("id,n1,n2,n3,n4,n5,n6,n7,n8,n9,n10\n1,1,2,3,4,5,6,7,8,9,10\n", encoding="ascii")
            cad, cwr = root / "part.SLDPRT", root / "study.CWR"
            cad.write_bytes(b"test geometry")
            cwr.write_bytes(b"test mesh database")
            mesh = dict(schema_version=1, representation="Tet10", model=str(cad), cwr=str(cwr),
                        model_sha256=digest(cad), cwr_sha256=digest(cwr), nodes_sha256=digest(nodes),
                        elements_sha256=digest(elements), NodeCount=10, ElementCount=1)
            manifest = root / "thermal-solid-mesh.json"
            manifest.write_text(json.dumps(mesh), encoding="utf-8")
            conditions, field, receipt = root / "heat.json", root / "temperature.csv", root / "receipt.json"
            faces = [dict(id="base", native_node_ids=[1, 2, 3, 5, 6, 7], type="temperature", temperature_K=353.15)]
            for index, ids in enumerate(([1, 2, 4, 5, 8, 9], [1, 3, 4, 7, 8, 10], [2, 3, 4, 6, 9, 10])):
                faces.append(dict(id=f"wall-{index}", native_node_ids=ids, type="insulated"))
            conditions.write_text(json.dumps(dict(conductivity_W_mK=47, average_face="base", faces=faces)), encoding="utf-8")
            done = subprocess.run([sys.executable, "-B", SCRIPTS / "steady_solid_thermal.py", nodes, elements,
                                   conditions, "--output", receipt, "--fields", field], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            transfer = dict(mesh_manifest_sha256=digest(manifest), temperature_receipt_sha256=digest(receipt),
                            temperature_sha256=digest(field), thermal_request_sha256=digest(conditions))
            _, _, _, temperatures = load_inputs(root, transfer, field, receipt)
            self.assertEqual(len(temperatures), 10)
            for value in temperatures.values():
                self.assertAlmostEqual(value, 353.15)
            with self.assertRaisesRegex(ValueError, "approved thermal request"):
                load_inputs(root, dict(transfer, thermal_request_sha256="0" * 64), field, receipt)
            report = json.loads(receipt.read_bytes())
            report["input_sha256"]["nodes"] = "0" * 64
            wrong_mesh = root / "wrong-mesh.json"
            wrong_mesh.write_text(json.dumps(report), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "different native mesh"):
                load_inputs(root, dict(transfer, temperature_receipt_sha256=digest(wrong_mesh)), field, wrong_mesh)
            shifted = root / "shifted.csv"
            rows = [line.split(",") for line in field.read_text(encoding="ascii").splitlines()[1:]]
            shifted.write_text("id,temperature_K\n" + "".join(f"{node},{float(value) + 20:.17g}\n" for node, value in rows),
                               encoding="ascii")
            with self.assertRaisesRegex(ValueError, "differs from the steady thermal solve receipt"):
                load_inputs(root, dict(transfer, temperature_sha256=digest(shifted)), shifted, receipt)


if __name__ == "__main__":
    unittest.main()
