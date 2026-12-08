"""Exercise the native drop geometry evidence protocol without opening SOLIDWORKS."""

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


NATIVE = Path(__file__).resolve().parents[1] / "skills/solidworks-static/native"


@unittest.skipUnless(os.name == "nt", "Native evidence uses the Windows .NET Framework")
class DropGeometryEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name)
        probe = root / "Probe.cs"
        probe.write_text("""
public partial class StaticRunner {
    public static int Main(string[] args) {
        try {
            object archive;
            var evidence=ArchiveDropGeometryEvidence(ReadObject(args[0]),args[1],out archive);
            var binding=BindDropGeometry(evidence,archive,Hash(args[2]),"Drop A","Base",
                                         bool.Parse(args[3]),bool.Parse(args[4]),bool.Parse(args[5]),bool.Parse(args[6]));
            System.Console.WriteLine(Json.Serialize(binding));
            return 0;
        } catch (System.Exception error) {
            System.Console.Error.WriteLine(error.Message);
            return 2;
        }
    }
}
""", encoding="utf-8")
        cls.executable = root / "Probe.exe"
        compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        build = subprocess.run([compiler, "/nologo", "/reference:System.Web.Extensions.dll", f"/out:{cls.executable}",
                                NATIVE / "StudyData.cs", NATIVE / "DropGeometry.cs", probe], capture_output=True)
        if build.returncode:
            raise RuntimeError((build.stdout + build.stderr).decode(errors="replace"))

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.model = self.root / "source.sldprt"
        self.model.write_bytes(b"approved CAD fixture bytes")
        self.evidence = {
            "schema_version": 1,
            "model_sha256": hashlib.sha256(self.model.read_bytes()).hexdigest(),
            "study": "Drop A",
            "configuration": "Base",
            "frame": "model_global",
            "source": "Checked saved setup and measured the target in the approved CAD frame",
            "gravity": {"reference_direction": [0.6, 0., 0.8], "reversed": True},
            "target": {"point_m": [0., 0., -.001], "normal": [0.6, 0., 0.8]},
        }

    def check(self, evidence, *, velocity_at_impact=False, normal_to_gravity=True, flip_gravity=True,
              flip_velocity=False, wrong_digest=False, error=None):
        with TemporaryDirectory(dir=self.root) as scratch:
            work = Path(scratch)
            archived = work / "output"
            archived.mkdir()
            request = work / "request.json"
            entry = {}
            if evidence is not None:
                path = work / "measurements.json"
                raw = json.dumps(evidence).encode()
                path.write_bytes(raw)
                digest = hashlib.sha256(raw).hexdigest()
                entry["geometry_evidence"] = {"path": str(path), "sha256": "f"*64 if wrong_digest else digest}
            request.write_text(json.dumps(entry), encoding="utf-8")
            run = subprocess.run([self.executable, request, archived, self.model, str(velocity_at_impact),
                                  str(normal_to_gravity), str(flip_gravity), str(flip_velocity)], capture_output=True)
            if error:
                self.assertEqual(run.returncode, 2, run.stderr)
                self.assertIn(error.encode(), run.stderr)
                return None
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(run.stdout)
            if evidence is not None:
                self.assertEqual(report["evidence"]["sha256"], digest)
                self.assertEqual((archived/report["evidence"]["path"]).read_bytes(), raw)
            return report

    def test_missing_evidence_preserves_native_only_status(self):
        for speed_mode in (True, False):
            with self.subTest(velocity_at_impact=speed_mode):
                report = self.check(None, velocity_at_impact=speed_mode)
                self.assertEqual(report["status"], "missing_independent_geometry_evidence")
                self.assertEqual(set(report["required_fields"]), {"gravity", "velocity", "target"} if speed_mode else {"gravity", "target"})
                self.assertEqual(report["model_sha256"], self.evidence["model_sha256"])

    def test_height_inherits_gravity_and_checks_the_target_pose(self):
        report = self.check(self.evidence)
        self.assertEqual(report["status"], "bound")
        self.assertEqual(report["binding_source"], "approved_independent_geometry")
        self.assertEqual(report["source"], self.evidence["source"])
        self.assertEqual(report["contact_event"], "first_geometric_contact")
        self.assertEqual(report["gravity"]["reversal_source"], "ICWDropTestSetup.FlipGravityDirection2")
        self.assertEqual(report["gravity"]["direction"], [-0.6, 0., -0.8])
        self.assertEqual(report["velocity"]["direction"], report["gravity"]["direction"])
        self.assertEqual(report["target"]["point_m"], [0., 0., -.001])
        self.assertEqual(report["target"]["orientation_type"], "normal_to_gravity")

    def test_velocity_can_approach_an_independently_bound_oblique_plane(self):
        evidence = deepcopy(self.evidence)
        evidence["gravity"] = {"reference_direction": [0, 0, -1], "reversed": False}
        evidence["velocity"] = {"reference_direction": [0.6, 0, 0.8], "reversed": True}
        evidence["target"]["normal"] = [1, 0, 0]
        settings = dict(velocity_at_impact=True, normal_to_gravity=False, flip_gravity=False, flip_velocity=True)
        report = self.check(evidence, **settings)
        self.assertEqual(report["gravity"]["direction"], [0, 0, -1])
        self.assertEqual(report["velocity"]["direction"], [-.6, 0, -.8])
        self.assertEqual(report["velocity"]["reversal_source"], "ICWDropTestSetup.FlipVelocityDirection2")
        self.assertEqual(report["target"]["orientation_type"], "parallel_to_reference_plane")
        self.check(evidence, **(settings | {"flip_velocity": False}), error="velocity reversal differs")
        self.check(evidence, **(settings | {"normal_to_gravity": True}), error="normal-to-gravity orientation")
        del evidence["velocity"]
        self.check(evidence, **settings, error="Missing field: velocity")

    def test_rejects_missing_or_wrongly_bound_evidence(self):
        self.check(self.evidence, wrong_digest=True, error="SHA-256 mismatch")
        for field, value, message in (
            ("model_sha256", "c"*64, "another CAD, study or configuration"),
            ("study", "Drop B", "another CAD, study or configuration"),
            ("configuration", "Other", "another CAD, study or configuration"),
            ("frame", "local", "model_global coordinate frame"),
            ("gravity", {"reference_direction": [0, 0, 2], "reversed": True}, "unit vector"),
            ("gravity", {"reference_direction": [0.6, 0, 0.8], "reversed": False}, "gravity reversal differs"),
            ("target", {"point_m": [0, 0]}, "Missing field: normal"),
            ("target", {"point_m": [0, 0], "normal": [0.6, 0, 0.8]}, "three components"),
            ("target", {"point_m": [0, 0, 0], "normal": [-0.6, 0, -0.8]}, "point into the target"),
        ):
            with self.subTest(field=field, value=value):
                self.check(self.evidence | {field: value}, error=message)
        missing = deepcopy(self.evidence)
        del missing["gravity"]
        self.check(missing, error="Missing field: gravity")
