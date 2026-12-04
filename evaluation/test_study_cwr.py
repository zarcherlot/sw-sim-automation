"""Exercise native study-to-CWR binding with real files, without a CAD session."""
import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


NATIVE = Path(__file__).resolve().parents[1] / "skills/solidworks-static/native"


@unittest.skipUnless(os.name == "nt", "Native readback uses the Windows .NET Framework")
class StudyDatabaseBinding(unittest.TestCase):
    def test_relocated_archive_must_match_the_named_study_and_both_file_digests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            active = root / "results"
            archive = root / "archive"
            active.mkdir()
            archive.mkdir()
            source = root / "Probe.cs"
            source.write_text("""
public partial class StaticRunner {
    public static int Main(string[] args) {
        try {
            string path = BoundStudyCwr(args[0], args[1], args[2], args[3]);
            VerifyStudyCwr(path, args[3], args[4]);
            return 0;
        } catch (System.IO.InvalidDataException e) {
            System.Console.Error.WriteLine(e.Message);
            return 2;
        }
    }
}
""", encoding="utf-8")
            exe = root / "Probe.exe"
            compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
            subprocess.run([compiler, "/nologo", "/reference:System.Web.Extensions.dll", f"/out:{exe}",
                            NATIVE / "StudyData.cs", source], check=True, capture_output=True)

            model, study = archive / "零件-01.sldprt", "静力-A"
            current = active / f"{model.stem}-{study}.CWR"
            copied = archive / current.name.lower()
            other = active / f"{model.stem}-B.CWR"
            alias = archive / other.name
            current.write_bytes(b"first result")
            copied.write_bytes(current.read_bytes())
            other.write_bytes(b"other result")
            alias.write_bytes(other.read_bytes())
            digest = hashlib.sha256(copied.read_bytes()).hexdigest()

            def check(file, expected, code, message=""):
                result = subprocess.run([exe, active, model, study, file, expected], capture_output=True)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(message.encode(), result.stderr)

            check(copied, digest, 0)
            check(alias, hashlib.sha256(alias.read_bytes()).hexdigest(), 2, "does not belong")
            copied.write_bytes(other.read_bytes())
            check(copied, digest, 2, "archived result database differs")
            copied.write_bytes(current.read_bytes())
            current.write_bytes(other.read_bytes())
            check(copied, digest, 2, "reopened study points to a different result database")
