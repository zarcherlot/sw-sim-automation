"""Exercise assembly result seals using file fixtures without launching SOLIDWORKS."""
import hashlib
import json
import os
from pathlib import Path
import math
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


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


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
            applied = dict(force_N=[0, 1, 0], moment_about_global_origin_Nm=[0, 0, 2])
            supported = dict(force_N=[0, -1, 0], moment_about_global_origin_Nm=[0, 0, -2])
            balance = dict(applied=applied, support_union=supported, force_residual_N=[0, 0, 0],
                           moment_residual_Nm=[0, 0, 0], force_residual_norm_N=0, moment_residual_norm_Nm=0,
                           force_tolerance_N=0.01, moment_tolerance_Nm=0.001)
            result = dict(study="Static", configuration="Default", result_step=1,
                          balance=balance, cwr_sha256=digest(self.cwr))
            self.write_fields(stage, result, [(i, 0, 0) for i in range(10)], "saved_study")
            write_json(stage / "result.json", result)

    def write_fields(self, stage, result, xyz, source):
        # Tied stress peaks, a signed displacement range and a different global URES controller.
        n = len(xyz)
        nodes = range(1, n+1)
        files = {
            "nodes.csv": ("id,x_mm,y_mm,z_mm", xyz),
            "tet10.csv": ("id,n1,n2,n3,n4,n5,n6,n7,n8,n9,n10", [range(1, 11)]),
            "displacements.csv": ("id,ux_mm,uy_mm,uz_mm", [(j, -j, 0) for j in nodes]),
            "equivalent-stress.csv": ("id,von_MPa", [(10 if j <= 3 else 5,) for j in nodes]),
            "reactions.csv": ("id,fx_N,fy_N,fz_N,mx_N_m,my_N_m,mz_N_m", [[0]*6]*n),
        }
        for name, (header, rows) in files.items():
            (stage/name).write_text(header+"\n"+"".join(
                f"{idx},"+",".join(map(str, row))+"\n" for idx, row in enumerate(rows, 1)), encoding="utf-8")
        identity = dict(item="Fixture", component="Arm-1", selection_index=0)
        group = dict(identity, area_mm2=2., selection_source=source, persist_ref="BA==", ids=[1, 2])
        write_json(stage/"face-node-groups.json", dict(nodes=n, elements=1, selection_node_sets=[group]))

        def peak(node, value):
            return dict(node=node, value=value, xyz_m=[v/1000 for v in xyz[node-1]])

        extrema = [dict(component="UX", minimum=peak(1, 1), maximum=peak(2, 2)),
                   dict(component="UY", minimum=peak(2, -2), maximum=peak(1, -1)),
                   dict(component="UZ", minimum=peak(1, 0), maximum=peak(2, 0))]
        region = dict(identity, nodes=2, displacement_extrema_mm=extrema, von_nodal_max_MPa=peak(2, 10))
        result.update(nodes=n, elements=1, frame="model_global", ures_max_mm=peak(n, math.sqrt(2*n*n)),
                      von_nodal_max_MPa=peak(3, 10), regions=[region],
                      tables={name: digest(stage/name) for name in [*files, "face-node-groups.json"]})

    def write_definitions(self):
        for phase in ("source", "work", "reopened"):
            write_json(self.run / f"definition-{phase}.json", dict(selection_ids={"boundary/0/0": "BA=="}, definition={
                "study": "Static", "configuration": "Default", "component_instances": self.instances,
                "boundaries": [dict(name="Fixture", state=0, selected=[dict(instance="Arm-1", kind="face")])]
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

    def test_resealed_summary_must_match_nodal_fields(self):
        self.prepare_separate_reopen(process=200)
        path = self.run/"reopened/result.json"
        initial = path.read_bytes()
        for label, change, message in (
            ("global stress", lambda r: r["von_nodal_max_MPa"].update(value=1), "Assembly extremum"),
            ("norm", lambda r: r["ures_max_mm"].update(value=10), "Assembly extremum"),
            ("coordinate", lambda r: r["ures_max_mm"].update(xyz_m=[9, 0, 0]), "Assembly extremum"),
            ("controller", lambda r: r["von_nodal_max_MPa"].update(node=4, xyz_m=[.003, 0, 0]), "Assembly extremum"),
            ("outside tie", lambda r: r["regions"][0].update(von_nodal_max_MPa=r["von_nodal_max_MPa"]),
             "Assembly extremum"),
            ("signed", lambda r: r["regions"][0]["displacement_extrema_mm"][1]["minimum"].update(value=2),
             "Assembly extremum"),
            ("channel", lambda r: r["regions"][0]["displacement_extrema_mm"][0].update(component="UY"),
             "Unexpected displacement component"),
            ("region", lambda r: r["regions"][0].update(component="Child-1/Arm-1"), "approved face group"),
            ("omitted", lambda r: r.update(regions=[]), "region count"),
            ("count", lambda r: r["regions"][0].update(nodes=1), "face node count"),
            ("missing", lambda r: r.pop("ures_max_mm"), "ures_max_mm"),
        ):
            with self.subTest(label=label):
                result = json.loads(initial)
                change(result)
                write_json(path, result)
                self.verify_created(2, message)

    def test_resealed_malformed_tables(self):
        self.prepare_separate_reopen(process=200)
        stage = self.run/"reopened"
        path = stage/"result.json"
        for table, original, replacement, message in (
            ("nodes.csv", "x_mm", "x_m", "header or units"),
            ("nodes.csv", "2,1,0,0", "1,1,0,0", "row ID"),
            ("displacements.csv", "3,3,-3,0", "3,NaN,-3,0", "Invalid assembly field"),
            ("displacements.csv", "3,3,-3,0\n", "", "row count"),
            ("equivalent-stress.csv", "4,5", "11,5", "row ID"),
            ("equivalent-stress.csv", "4,5", "4,-5", "Negative nodal"),
            ("face-node-groups.json", "[1, 2]", "[1, 1]", "repeated assembly face node"),
            ("face-node-groups.json", "BA==", "AQ==", "saved boundary"),
            ("face-node-groups.json", '"nodes": 10', '"nodes": 11', "mesh counts"),
        ):
            with self.subTest(table=table, replacement=replacement):
                data = stage/table
                result, content = path.read_bytes(), data.read_bytes()
                self.assertIn(original, data.read_text())
                data.write_text(data.read_text().replace(original, replacement))
                row = json.loads(result)
                row["tables"][table] = digest(data)
                write_json(path, row)
                self.verify_created(2, message)
                data.write_bytes(content)
                path.write_bytes(result)

    def test_legacy_both_summaries_changed(self):
        for phase in ["live", "reopened"]:
            path = self.run/phase/"result.json"
            result = read_json(path)
            result["von_nodal_max_MPa"]["value"] = 1
            write_json(path, result)
        self.verify(2, "Assembly extremum")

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

    def prepare_bolt_reopen(self, count, *, bound_contact):
        request = read_json(self.approved)
        base, top = "Arm-1", "Child-1/Arm-1"
        material = dict(name="Steel", young_pa=2e11, poisson=0.3, density_kg_m3=7850)
        support = dict(component=base, face_id="AQ==")
        contact_source = dict(component=base, face_id="Ag==")
        contact_target = dict(component=top, face_id="Aw==")
        request["face_groups"][0].update(selection_source="cad_face", face_id=support["face_id"])
        request["create"] = dict(material=material, fixed_faces=[support], face_forces=[], bonded_pairs=[],
                                 no_penetration_pair=dict(source=contact_source, target=contact_target,
                                                          friction_coefficient=0), bolts=[])
        creation = dict(configuration="Default", target_study_present=False, component_instances=self.instances,
                        model_sha256=request["model_sha256"])
        cwr_hash = digest(self.cwr)
        bolt_results, bolt_seats = [], []
        selection_ids = {"boundary/0/0": "BA==", "contacts/0/source/0": "BQ==", "contacts/0/target/0": "Bg=="}
        boundaries = [dict(name="Fixture", state=0, type=1, parameters=dict(kind="restraint", restraint_type="swsRestraintTypeFixed"),
                           selected=[dict(kind="face", instance=base)])]
        mesh_coords = [(99, 99, 99)]
        for index in range(count):
            head_id, nut_id = ("Bw==", "CA==") if index == 0 else ("CQ==", "Cg==")
            request["create"]["bolts"].append(dict(
                head=dict(component=top, edge_id=head_id), nut=dict(component=base, edge_id=nut_id),
                head_diameter_mm=14, nut_diameter_mm=14, shank_diameter_mm=6, preload_N=1000))
            parameters = dict(kind="bolt", nut_instance=base, head_diameter_mm=14, nut_diameter_mm=14,
                              shank_diameter_mm=6, preload_N=1000, native_axis_nut_to_head=[0, 0, 1])
            if count == 2:
                parameters.update(request_index=index, head_instance=top, approved_head_edge_id=head_id,
                                  approved_nut_edge_id=nut_id, young_pa=material["young_pa"], poisson=material["poisson"])
            name = f"Bolt-{index+1}"
            boundaries.append(dict(name=name, type=36, state=0, parameters=parameters))
            bolt = dict(name=name, step=1, native_step_count=1, code=0, unit_system="SI", frame="assembly_global",
                        case_kind="preload_only", axis_nut_to_head=[0, 0, 1], cwr_sha256=cwr_hash,
                        data_raw=[0, 0, 0, 0, 0, 0, 1000, 1000, *([0]*8)],
                        axial_N=[0, 0, 1000], axial_signed_N=1000, shear_N=[0, 0, 0], shear_resultant_N=0)
            seats = {}
            for end, instance, edge, z, sign in (("head", top, head_id, 12, 1), ("nut", base, nut_id, 0, -1)):
                x0 = index * 30
                ids = list(range(len(mesh_coords)+1, len(mesh_coords)+7))
                for n in range(6):
                    angle = n * math.tau / 6
                    mesh_coords.append((x0+7*math.cos(angle), 7*math.sin(angle), z))
                seat = dict(instance=instance, approved_edge_id=edge, center_m=[x0/1000, 0, z/1000],
                            normal=[0, 0, sign], hole_radius_m=0.004, bearing_radius_m=0.007)
                seats[end] = seat
                bolt[end] = dict(seat, resolved_edge_id=edge, bearing_face_id="Cw==", node_ids=ids,
                                 max_angular_gap_rad=math.tau/6)
            bolt_results.append(bolt)
            bolt_seats.append(seats)
        properties = {name: dict(value=material[key], temperature_curve=False)
                      for name, key in (("EX", "young_pa"), ("NUXY", "poisson"), ("DENS", "density_kg_m3"))}
        state = dict(study="Static", configuration="Default", component_instances=self.instances,
                     materials=[dict(material=dict(name="Steel", model_type=0, properties_SI=properties))],
                     boundaries=boundaries, contacts=dict(global_type=1, sets=[dict(
                         State=0, ContactSetType=0, Options=2, friction=False, friction_coefficient=0,
                         source=[dict(kind="face", instance=base, selection_code=0)],
                         target=[dict(kind="face", instance=top, selection_code=0)])]))
        definition = dict(definition=state, selection_ids=selection_ids)
        if bound_contact:
            creation.update(bolt_seats=bolt_seats, contact_pair=dict(source_face_id=contact_source["face_id"],
                                                                    target_face_id=contact_target["face_id"]))
        write_json(self.run / "creation-source.json", creation)
        write_json(self.approved, request)
        shutil.copyfile(self.approved, self.run / "request.json")
        for phase in ("work", "reopened"):
            write_json(self.run / f"definition-{phase}.json", definition)
        mesh = self.run / "mesh.json"
        write_json(mesh, dict(read_json(mesh), nodes=len(mesh_coords)))
        self.prepare_separate_reopen(process=200)

        stage = self.run / "reopened"
        result_file = stage / "result.json"
        result = read_json(result_file)
        self.write_fields(stage, result, mesh_coords, "cad_face")
        result["balance"]["applied"]["force_N"] = result["balance"]["support_union"]["force_N"] = [0, 0, 0]
        for side in ("applied", "support_union"):
            result["balance"][side]["moment_about_global_origin_Nm"] = [0, 0, 0]
        contact = dict(step=1, frame="assembly_global", source_instance=base, target_instance=top,
                       friction_coefficient=0, activation="active", observations=[dict(
                           type="normal", source_code=0, target_code=0, source_N=[0, 0, -1000],
                           target_N=[0, 0, 1000], residual_N=[0, 0, 0])])
        if bound_contact:
            contact["binding"] = dict(creation["contact_pair"], cwr_sha256=cwr_hash)
        result["local_contact"] = contact
        if count == 1:
            result["bolt"] = bolt_results[0]
        else:
            result["bolts"] = bolt_results
        self.write_bolt_reopen(result)
        return result

    def write_bolt_reopen(self, result):
        stage = self.run / "reopened"
        write_json(stage / "result.json", result)
        if "bolt" in result:
            write_json(stage / "bolt-result.json", result["bolt"])
        else:
            write_json(stage / "bolt-results.json", dict(bolts=result["bolts"]))
        contact = stage / "contact-result.json"
        if "local_contact" in result:
            write_json(contact, result["local_contact"])
        else:
            contact.unlink(missing_ok=True)

    def verify_created(self, code, message):
        self.verify(code, message, schema="saved-assembly-static/2")

    def test_archived_single_bolt_contact_format(self):
        self.prepare_bolt_reopen(1, bound_contact=False)
        self.verify_created(0, '"ok":true')

    def test_dual_bolt_bound_contact_format(self):
        self.prepare_bolt_reopen(2, bound_contact=True)
        self.verify_created(0, '"ok":true')

    def test_contact_cancellation_checked_separately_from_physical_balance(self):
        result = self.prepare_bolt_reopen(2, bound_contact=True)
        row = result["local_contact"]["observations"][0]
        row.update(source_N=[0, 0, -7999.999989439881], target_N=[0, 0, 7999.999989439876],
                   residual_N=[0, 0, -4.547473508864641e-12])
        self.write_bolt_reopen(result)
        self.verify_created(0, '"ok":true')
        for magnitude, residual in [(8000, 1.e-10), (1.e16, 1.e-7)]:
            row.update(source_N=[0, 0, -magnitude], target_N=[0, 0, magnitude], residual_N=[0, 0, residual])
            self.write_bolt_reopen(result)
            self.verify_created(2, "Inconsistent contact residual")
        row.update(source_N=[-8000, 0, 0], target_N=[8000, 0, .01], residual_N=[0, 0, .0100000000001])
        self.write_bolt_reopen(result)
        self.verify_created(2, "Contact action–reaction exceeds")

    def test_rehashed_native_bolt_axial_or_shear_summary(self):
        result = self.prepare_bolt_reopen(2, bound_contact=True)
        for field, bad in (("axial_signed_N", -1000), ("shear_N", [0, 0, 1])):
            with self.subTest(field=field):
                bolt = result["bolts"][0]
                original = bolt[field]
                bolt[field] = bad
                self.write_bolt_reopen(result)
                self.verify_created(2, "Reported bolt axial or shear force disagrees")
                bolt[field] = original

    def test_rehashed_bolt_imprint_missing_or_wrong_mesh_node(self):
        result = self.prepare_bolt_reopen(2, bound_contact=True)
        for node, message in ((50000000, "is absent from the archived mesh"), (1, "outside the approved bolt imprint circle")):
            with self.subTest(node=node):
                result["bolts"][0]["head"]["node_ids"][0] = node
                self.write_bolt_reopen(result)
                self.verify_created(2, message)

    def test_rehashed_bolt_contact_record_removed_on_both_sides(self):
        result = self.prepare_bolt_reopen(2, bound_contact=False)
        del result["local_contact"]
        self.write_bolt_reopen(result)
        self.verify_created(2, "Missing native contact result")

    def test_rehashed_contact_invalid_binding_step_status_or_force(self):
        from copy import deepcopy

        result = self.prepare_bolt_reopen(2, bound_contact=True)
        correct = result["local_contact"]
        for change, message in (
            (lambda contact: contact.pop("binding"), "Missing approved face and CWR binding"),
            (lambda contact: contact["binding"].update(source_face_id="AQ=="), "does not bind the approved face selections"),
            (lambda contact: contact.update(target_instance="Arm-1"), "differs from the approved instances"),
            (lambda contact: contact.update(step=2), "differs from the approved instances, step or friction"),
            (lambda contact: contact["observations"][0].update(target_code=1), "Native contact result query failed"),
            (lambda contact: contact["observations"][0].update(target_N=[0, 0, 900], residual_N=[0, 0, -100]),
             "Contact action–reaction exceeds"),
        ):
            with self.subTest(message=message):
                result["local_contact"] = deepcopy(correct)
                change(result["local_contact"])
                self.write_bolt_reopen(result)
                self.verify_created(2, message)
