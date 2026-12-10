"""Exercise assembly result seals using file fixtures without launching SOLIDWORKS."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


CLI = Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts/sw-static.ps1"
PWSH = shutil.which("pwsh")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


@unittest.skipUnless(os.name == "nt" and PWSH, "The offline native launcher requires Windows and PowerShell")
class AssemblyStaticEvidence(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.run = root / "run"
        self.run.mkdir()
        self.approved = root / "approved.json"
        self.manifest = self.run / "assembly-static-manifest.json"
        self.cwr = self.run / "Root-Static.CWR"
        self.cwr.write_bytes(b"new solver database")

        model = self.run / "work/Root.SLDASM"
        child = self.run / "work/sub/Child.SLDASM"
        part = self.run / "work/parts/Arm.SLDPRT"
        for cad in (model, child, part):
            cad.parent.mkdir(parents=True, exist_ok=True)
            cad.write_bytes(cad.name.encode("ascii"))
        components = {"sub/Child.SLDASM": digest(child), "parts/Arm.SLDPRT": digest(part)}
        transform = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
        self.instances = {
            "Child-1": dict(file="sub/Child.SLDASM", configuration="Default", transform=transform),
            "Child-1/Arm-1": dict(file="parts/Arm.SLDPRT", configuration="Default", transform=transform),
            "Arm-1": dict(file="parts/Arm.SLDPRT", configuration="Default", transform=transform),
        }
        request = dict(model=str(root / "approved/Root.SLDASM"), model_sha256=digest(model),
                       study="Static", configuration="Default", component_sha256=components,
                       component_instances=self.instances, mesh_scale=0.75,
                       face_groups=[dict(item="Fixture", selection_index=0, component="Arm-1")],
                       balance=dict(force_tolerance_N=0.01, moment_tolerance_Nm=0.001))
        write_json(self.approved, request)
        shutil.copyfile(self.approved, self.run / "request.json")
        write_json(self.run / "cad.json", dict(source_model_sha256=digest(model), model_sha256=digest(model),
                   component_sha256=components, saved_references={
                       "Root.SLDASM": ["sub/Child.SLDASM", "parts/Arm.SLDPRT"],
                       "sub/Child.SLDASM": ["parts/Arm.SLDPRT"], "parts/Arm.SLDPRT": [],
                   }))
        self.write_definitions()
        self.mesh_hash = hashlib.sha256(b"mesh-only database").hexdigest()
        write_json(self.run / "mesh.json", dict(code=0, scale=0.75, nodes=10, elements=1, failed=False,
                   mesh_only_cwr_sha256=self.mesh_hash))
        write_json(self.run / "solver.json", dict(code=0, solved_cwr_sha256=digest(self.cwr),
                   mesh_only_cwr_sha256=self.mesh_hash))
        for phase in ("live", "reopened"):
            stage = self.run / phase
            stage.mkdir()
            tables = {}
            for table in ("nodes.csv", "tet10.csv", "displacements.csv", "equivalent-stress.csv",
                          "reactions.csv", "face-node-groups.json"):
                file = stage / table
                file.write_text(table, encoding="utf-8")
                tables[table] = digest(file)
            applied = dict(force_N=[0, 1, 0], moment_about_global_origin_Nm=[0, 0, 2])
            supported = dict(force_N=[0, -1, 0], moment_about_global_origin_Nm=[0, 0, -2])
            balance = dict(applied=applied, support_union=supported, force_residual_N=[0, 0, 0],
                           moment_residual_Nm=[0, 0, 0], force_residual_norm_N=0, moment_residual_norm_Nm=0,
                           force_tolerance_N=0.01, moment_tolerance_Nm=0.001)
            write_json(stage / "result.json", dict(study="Static", configuration="Default", result_step=1,
                       nodes=10, elements=1, tables=tables, balance=balance, cwr_sha256=digest(self.cwr)))

    def write_definitions(self):
        for phase in ("source", "work", "reopened"):
            write_json(self.run / f"definition-{phase}.json", dict(definition={
                "study": "Static", "configuration": "Default", "component_instances": self.instances
            }))

    def inventory(self):
        return [dict(path=path.relative_to(self.run).as_posix(), length=path.stat().st_size,
                     sha256=digest(path)) for path in sorted(self.run.rglob("*"))
                if path.is_file() and path != self.manifest]

    def prepare_separate_reopen(self, process):
        shutil.rmtree(self.run / "live")
        (self.run / "definition-reopened.json").rename(self.run / "reopened/definition-reopened.json")
        write_json(self.run / "save.json", dict(saved=True, errors=0))
        receipt = self.run / "assembly-static-solve.json"
        entries = [entry for entry in self.inventory() if not entry["path"].startswith("reopened/")]
        write_json(receipt, dict(schema="saved-assembly-static-solve/1", native_adapter_process_id=100, files=entries))
        write_json(self.run / "reopened/verification.json", dict(
            schema="saved-assembly-static/2", study="Static", configuration="Default",
            solve_receipt_sha256=digest(receipt), model_sha256=digest(self.run / "work/Root.SLDASM"),
            cwr_sha256=digest(self.cwr), native_adapter_process_id=process,
            native_solver_invoked=False, reopen_matched=True))

    def verify(self, code, message, schema="saved-assembly-static/1"):
        write_json(self.manifest, dict(schema=schema, files=self.inventory()))
        result = subprocess.run([PWSH, "-NoProfile", "-File", CLI, "-Action", "verify",
                                 "-InputFile", self.manifest, "-ExpectedSha256", digest(self.manifest),
                                 "-InputsFile", self.approved, "-RunDirectory", self.run],
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertIn(message, result.stdout if code == 0 else result.stderr)

    def test_verified_nested_run(self):
        self.verify(0, '"ok":true')

    def test_sealing_the_separate_native_reopen(self):
        self.prepare_separate_reopen(process=200)
        self.verify(0, '"schema":"saved-assembly-static/2"', schema="saved-assembly-static/2")

    def test_claiming_solver_process_as_reopen_is_rejected(self):
        self.prepare_separate_reopen(process=100)
        self.verify(2, "does not match the separately saved solve", schema="saved-assembly-static/2")

    def test_rehashing_manifest_does_not_override_solve_receipt(self):
        self.prepare_separate_reopen(process=200)
        self.cwr.write_bytes(b"other solved database")
        write_json(self.run / "solver.json", dict(code=0, solved_cwr_sha256=digest(self.cwr),
                   mesh_only_cwr_sha256=self.mesh_hash))
        self.verify(2, "Assembly evidence fingerprint differs", schema="saved-assembly-static/2")

    def test_old_mesh_database_is_rejected_even_with_a_new_file_inventory(self):
        self.cwr.write_bytes(b"mesh-only database")
        write_json(self.run / "solver.json", dict(code=0, solved_cwr_sha256=digest(self.cwr),
                   mesh_only_cwr_sha256=self.mesh_hash))
        self.verify(2, "does not bind a fresh successful CWR")

    def test_repeated_instance_with_wrong_configuration_is_rejected(self):
        self.instances["Child-1/Arm-1"]["configuration"] = "Other"
        self.write_definitions()
        self.verify(2, "Resolved component instances differ from approval")
