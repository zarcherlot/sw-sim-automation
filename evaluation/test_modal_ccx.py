import math
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
import unittest

try:
    import numpy as np
    import scipy  # Required by the benchmark entry point's beam solver.
except ImportError:
    raise unittest.SkipTest("Modal benchmark regressions require NumPy and SciPy.")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from modal_benchmark import mode_evidence
from modal_ccx import check_frd_geometry, digest, export_deck, read, read_binary_displacements, write


COMPONENTS = b" -5  D1\n -5  D2\n -5  D3\n -5  ALL\n"
SPECTRUM = [{"mode": 1, "hz": 1.0, "eigenvalue_rad2_s2": 4*math.pi**2}]


def binary_frd(rows, frequency=1.0):
    header = f"    1PMODE   1\n  100CL  101 {frequency:.9f}   {len(rows)}  2  1MODAL  2\n -4  DISP  4  1\n"
    return (header.encode("ascii") + COMPONENTS +
            b"".join(struct.pack("<i3f", *row) for row in rows) + b" 9999\n")


def native_fixture(root):
    root.mkdir()
    tables = root / "mesh-reopened"
    tables.mkdir()
    (tables / "nodes.csv").write_bytes(
        b"id,x_m,y_m,z_m\n11,0,0,0\n12,1,0,0\n13,0,1,0\n14,0,0,1\n"
        b"15,.5,0,0\n16,.5,.5,0\n17,0,.5,0\n18,0,0,.5\n19,.5,0,.5\n20,0,.5,.5\n")
    (tables / "elements.csv").write_bytes(b"id,c1,c2,c3,c4,c5,c6,c7,c8,c9,c10\n7,11,12,13,14,15,16,17,18,19,20\n")
    (root / "part.sldprt").write_bytes(b"pinned simulation model")
    (root / "mesh.cwr").write_bytes(b"pinned simulation mesh")
    write(root / "modal-run.json", {
        "model": "part.sldprt", "model_sha256": digest(root / "part.sldprt"),
        "cwr": "mesh.cwr", "cwr_sha256": digest(root / "mesh.cwr"),
        "reopened": {"nodes": 10, "elements": 1, "nodes_sha256": digest(tables / "nodes.csv"),
                     "elements_sha256": digest(tables / "elements.csv")}
    })
    ident = {"study": "frequency", "configuration": "Default", "analysis_type": 1,
             "mesh_type": 0, "mesh_quality": 1}
    write(root / "definition-reopened.json", ident)
    props = {name: {"value": value, "temperature_curve": False}
             for name, value in [("EX", 2e9), ("NUXY", 0.0), ("DENS", 1200.)]}
    write(root / "definition.json", {
        **ident, "materials": [{"material": {"model_type": 0, "properties_SI": props}}],
        "boundaries": [{"State": 0, "Type": 2, "Name": "Fixed",
                        "selected": [{"nodes": [11,13,14,17,18,20]}],
                        "parameters": {"kind": "restraint", "restraint_type": "swsRestraintTypeFixed"}}]
    })


class ModalFieldOutputTests(unittest.TestCase):
    def test_oblique_reference_constraint_is_transferred_as_a_global_equation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / "native"
            native_fixture(native)
            definition_path = native / "definition.json"
            definition = read(definition_path)
            definition["boundaries"].append({
                "State": 0, "Type": 2, "Name": "Oblique", "selected": [{"nodes": [12]}],
                "reference": {"plane_transform": [.8,.6,0,-.6,.8,0,0,0,1]},
                "parameters": {"kind": "restraint", "restraint_type": "swsRestraintTypeReferenceGeometry",
                               "coordinate_type": 1, "translation_enabled": [True,False,False],
                               "rotation_enabled": [False,False,False], "translation": [0,0,0],
                               "rotation": [0,0,0]}
            })
            write(definition_path, definition)
            deck = export_deck(native, root / "ccx", {"mode_count": 1})
            equation, = read(deck.with_name("transfer.json"))["constraint_equations"]["2"]
            np.testing.assert_allclose(equation, [[1,1.],[2,.75]], atol=1e-12)
            self.assertIn("*EQUATION\n2\n", deck.read_text(encoding="ascii"))
            definition["boundaries"][-1]["reference"] = None
            write(definition_path, definition)
            with self.assertRaisesRegex(ValueError, "verified Cartesian restraint frame"):
                export_deck(native, root / "missing-frame", {"mode_count": 1})

    def test_contact_inventory_is_checked_before_deck_creation(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / "native"
            native_fixture(native)
            for filename in ("definition.json", "definition-reopened.json"):
                path = native / filename
                definition = read(path)
                definition["contact"] = dict(global_contact="interacting", sheet_bodies=0, component_overrides=0,
                                             local_sets=1)
                write(path, definition)
            with self.assertRaisesRegex(ValueError, "explicit interaction transfer"):
                export_deck(native, root / "ccx", {"mode_count": 1})
            self.assertFalse((root / "ccx").exists())

    def test_ascii_geometry_rejects_a_coordinate_with_a_truncated_exponent(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            deck = root / "modal.inp"
            deck.write_text("*NODE,NSET=ALLNODES\n2,-2.54e-02,2.54e-02,-1.32116042593e-08\n*STEP\n", encoding="ascii")
            frd = root / "modal.frd"
            text = "    2C       1     1\n -1         2-2.54000E-02 2.54000E-02-1.32116E-08\n -3\n"
            frd.write_text(text, encoding="ascii")
            self.assertEqual(check_frd_geometry(deck, frd), {"nodes": 1, "frd_coordinate_format": 1})
            frd.write_text(text.replace("-1.32116E-08", "-1.32116E+00"), encoding="ascii")
            with self.assertRaisesRegex(ValueError, "coordinates differ from the deck for node 2"):
                check_frd_geometry(deck, frd)

    def test_binary_geometry_uses_its_coordinate_format_and_node_ids(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            deck = root / "modal.inp"
            deck.write_text("*NODE\n1,0,0,0\n2,.02,0,-1.3211604e-08\n*FREQUENCY\n", encoding="ascii")
            frd = root / "modal.frd"
            for encoding, layout in ((2, "<i3f"), (3, "<i3d")):
                with self.subTest(encoding=encoding):
                    head = f"    2C       2     {encoding}\n".encode("ascii")
                    second = struct.pack(layout, 2, .02, 0, -1.3211604e-08)
                    frd.write_bytes(head + second + struct.pack(layout, 1, 0, 0, 0))
                    self.assertEqual(check_frd_geometry(deck, frd), {"nodes": 2, "frd_coordinate_format": encoding})
                    frd.write_bytes(head + second + struct.pack(layout, 2, 0, 0, 0))
                    with self.assertRaisesRegex(ValueError, "node IDs differ"):
                        check_frd_geometry(deck, frd)

    def test_binary_export_only_changes_the_field_output_request(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            native_fixture(root / "native")
            ascii_deck = export_deck(root / "native", root / "ascii", {"mode_count": 1})
            binary_deck = export_deck(root / "native", root / "binary", {"mode_count": 1, "field_encoding": "binary"})
            self.assertEqual(binary_deck.read_bytes(), ascii_deck.read_bytes().replace(b"*NODE FILE", b"*NODE OUTPUT"))
            self.assertEqual(read(binary_deck.with_name("transfer.json"))["field_encoding"], "binary")
            with self.assertRaisesRegex(ValueError, "encoding"):
                export_deck(root / "native", root / "invalid", {"mode_count": 1, "field_encoding": "invalid"})

    def test_benchmark_reads_default_ascii_and_pinned_binary_fields(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "modal.inp").write_bytes(b"*BOUNDARY\n1,1,1\n1,2,2\n1,3,3\n*STEP\n")
            (root / "modal.dat").write_bytes(f"E I G E N V A L U E   O U T P U T\n1 {4*math.pi**2} {2*math.pi} 1\n".encode("ascii"))
            rows = [(2, 0.0, 0.0, 0.5), (1, 0.0, 0.0, 0.0)]
            ascii_rows = "".join(f" -1{node:10d}{x:12.5E}{y:12.5E}{z:12.5E}\n" for node,x,y,z in rows)
            ascii_frd = ("    1PMODE   1\n -4  DISP  4  1\n" + ascii_rows + " -3\n").encode("ascii")
            write(root / "transfer.json", {"native_ids": [11,17]})
            field = root / "modal.frd"
            field.write_bytes(ascii_frd)
            ascii_result = mode_evidence(root, "ccx")
            self.assertEqual(ascii_result[1][1], {"components": [0.0,0.0,1.0],
                                                   "translation_constraint_residual": 0.0,
                                                   "peak_native_node": 17})
            write(root / "transfer.json", {"native_ids": [11,17], "field_encoding": "binary"})
            field.write_bytes(binary_frd(rows))
            self.assertEqual(mode_evidence(root, "ccx"), ascii_result)

    def test_packed_vectors_keep_precision_and_require_solver_identity(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "modal.frd"
            rows = [(100, 0.0, 0.123456789, 0.0), (4, 1.0, 2.0, 3.0)]
            path.write_bytes(binary_frd(rows))
            fields = read_binary_displacements(path,[4,100],SPECTRUM)
            self.assertEqual(fields[1][100][1], float(np.float32(0.123456789)))
            with self.assertRaisesRegex(ValueError, "node set"):
                read_binary_displacements(path,[4,99],SPECTRUM)
            path.write_bytes(binary_frd(rows, frequency=1.25))
            with self.assertRaisesRegex(ValueError, "frequency differs"):
                read_binary_displacements(path,[4,100],SPECTRUM)
            path.write_bytes(binary_frd(rows)[:-20])
            with self.assertRaisesRegex(ValueError, "Truncated"):
                read_binary_displacements(path,[4,100],SPECTRUM)


if __name__ == "__main__":
    unittest.main()
