import copy
import csv
import math
import shutil
import subprocess
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

try:
    import numpy as np
    import scipy
    from scipy.special import ellipe
except ImportError:
    raise unittest.SkipTest("Plane-frame modal regressions require NumPy and SciPy.")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from modal_beam import cad_section_inertias, fixed_degrees, native_line_data, solve_beam, xy_subspace_alignment
from modal_benchmark import compute, measured, seal, solve_level, verify
from modal_ccx import digest, read, write


AXES = ((1, 0), (0, 1), (-1, 0), (0, -1))
Z = 0.2
WIDTH = 0.02
AREA = WIDTH**2
SECTION_INERTIA = WIDTH**4/12
E = 2e11
DENSITY = 8000.0
REFERENCE_TYPE = "swsRestraintTypeReferenceGeometry"


def settings():
    points = [[x, y, Z] for x, y in AXES]
    return {"mode_family": "xy", "mode_count": 12, "section_width_m": WIDTH, "rigid_modes": 0,
            "supports": {"Pins": {"kind": REFERENCE_TYPE, "points_m": points, "joint_valence": 1, "dofs": [0, 1, 2, 3, 4]},
                         "Center": {"kind": REFERENCE_TYPE, "points_m": [[0, 0, Z]], "joint_valence": 4, "dofs": [2, 3, 4]}},
            "shape_points_m": [[x*s, y*s, Z] for x, y in AXES for s in (0.11, 0.23, 0.44, 0.68, 0.86)],
            "xy_subspace_mac_min": 0.99}


def make_native(folder, segments, config):
    mesh = folder / "mesh-reopened"
    mesh.mkdir(parents=True)
    points = [[1, 0, 0, Z]]
    lines = []
    for x, y in AXES:
        previous = 1
        for step in range(1, segments+1):
            node = len(points) + 1
            points.append([node, step*x/segments, step*y/segments, Z])
            lines.append([len(lines)+1, previous, node])
            previous = node
    physical_count = len(points)
    points.append([physical_count+1, 0, 0.015, Z])
    for row in lines:
        row.append(physical_count+1)
    for path, header, rows in ((mesh/"nodes.csv", ["id", "x_m", "y_m", "z_m"], points),
                               (mesh/"elements.csv", ["id", "a", "b", "orientation"], lines)):
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows(rows)
    for name in ("fixture.sldprt", "fixture.cwr"):
        (folder/name).write_bytes(name.encode("ascii"))
    write(folder/"modal-run.json", {"model": "fixture.sldprt", "model_sha256": digest(folder/"fixture.sldprt"),
                                   "cwr": "fixture.cwr", "cwr_sha256": digest(folder/"fixture.cwr"),
                                   "reopened": {"nodes": len(points), "elements": len(lines),
                                                "nodes_sha256": digest(mesh/"nodes.csv"), "elements_sha256": digest(mesh/"elements.csv")}})
    write(folder/"mesh.json", {"size_m": 1/segments})
    fixtures = []
    for name, item in config["supports"].items():
        mask = [dof in item["dofs"] for dof in range(6)]
        fixtures.append({"Name": name, "State": 0, "Type": 2, "selected": [],
                         "reference": {"plane_transform": np.eye(3).ravel().tolist() + [0, 0, 0, 1]},
                         "parameters": {"kind": "restraint", "restraint_type": REFERENCE_TYPE, "coordinate_type": 1,
                                        "translation_enabled": mask[:3], "rotation_enabled": mask[3:],
                                        "translation": [0, 0, 0], "rotation": [0, 0, 0]}})
    material = {"model_type": 0, "properties_SI": {key: {"value": value, "temperature_curve": False}
                for key, value in (("EX", E), ("NUXY", 0.3), ("DENS", DENSITY))}}
    transverse = SECTION_INERTIA + AREA/12
    solids = []
    for x, y in AXES:
        props = [.5*x, .5*y, Z, AREA, 4*WIDTH + 2*AREA, AREA,
                 2*SECTION_INERTIA if x else transverse, 2*SECTION_INERTIA if y else transverse,
                 transverse, 0., 0., 0.]
        solids.append({"volume_m3": AREA, "unit_density_mass_properties": props})
    write(folder/"definition.json", {"mesh_type": 4, "solid_geometry": solids,
                                    "materials": [{"BeamType": 0, "BeamEnd1ConnectionType": 0, "BeamEnd2ConnectionType": 0,
                                                   "material": material}], "boundaries": fixtures})


class PlaneBeamModesTests(unittest.TestCase):
    def test_inertia_binds_crossing_members_with_shared_centroid_and_trim_offset(self):
        with TemporaryDirectory() as folder:
            native = Path(folder)
            config = settings()
            make_native(native, 2, config)
            path = native/"definition.json"
            definition = read(path)
            length = 2
            transverse = AREA*length**3/12 + SECTION_INERTIA*length
            definition["solid_geometry"] = []
            for axis, offset in ((0, 0), (1, .004*WIDTH)):
                moments = [transverse] * 3
                moments[axis] = 2*SECTION_INERTIA*length
                definition["solid_geometry"].append({"volume_m3": AREA*length,
                    "unit_density_mass_properties": [offset, 0, Z, AREA*length, 4*WIDTH*length+2*AREA,
                                                     AREA*length, *moments, 0, 0, 0]})
            write(path,definition)
            bound, *_ = native_line_data(native, config)
            first, second = bound["cad_section_binding"]
            np.testing.assert_allclose(np.abs(first["neutral_axis"]),[1,0,0])
            np.testing.assert_allclose(np.abs(second["neutral_axis"]),[0,1,0])
            self.assertAlmostEqual(second["centroid_offset_m"], .004*WIDTH)

    def test_indistinguishable_parallel_lines_cannot_be_bound(self):
        points = {1:np.array([0,0,0]), 2:np.array([1,0,0]),
                  3:np.array([0,.002*WIDTH,0]), 4:np.array([1,.002*WIDTH,0])}
        transverse = AREA/12 + SECTION_INERTIA
        body = {"unit_density_mass_properties": [.5,.001*WIDTH,0,AREA,4*WIDTH+2*AREA,AREA,
                                                 2*SECTION_INERTIA,transverse,transverse,0,0,0]}
        with self.assertRaisesRegex(ValueError, "Multiple mesh axes"):
            cad_section_inertias([body],points,[(1,1,2),(2,3,4)],AREA,AREA,SECTION_INERTIA,4*WIDTH,
                                 inertia_tolerance=.025,perimeter_tolerance=.025)

    def test_bending_mode_filter_follows_the_measured_rotated_beam_axis(self):
        with TemporaryDirectory() as folder:
            spectra = []
            for index, angle in enumerate((0, math.pi/4)):
                native = Path(folder)/f"beam-{index}"
                make_native(native, 6, settings())
                axis = np.array([math.cos(angle),math.sin(angle),0])
                mesh = native/"mesh-reopened"
                with (mesh/"nodes.csv").open("w", newline="", encoding="utf-8") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["id","x_m","y_m","z_m"])
                    writer.writerows([i+1,*(axis*i/6)] for i in range(7))
                    writer.writerow([8,0,0,WIDTH])
                with (mesh/"elements.csv").open("w", newline="", encoding="utf-8") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["id","a","b","orientation"])
                    writer.writerows([i,i,i+1,8] for i in range(1,7))
                receipt = read(native/"modal-run.json")
                receipt["reopened"].update(nodes=8, elements=6, nodes_sha256=digest(mesh/"nodes.csv"),
                                           elements_sha256=digest(mesh/"elements.csv"))
                write(native/"modal-run.json",receipt)
                definition = read(native/"definition.json")
                transverse = AREA/12 + SECTION_INERTIA
                tensor = transverse*np.eye(3) + (2*SECTION_INERTIA-transverse)*np.outer(axis,axis)
                definition["solid_geometry"] = [{"volume_m3":AREA,
                    "unit_density_mass_properties":[*(axis/2),AREA,4*WIDTH+2*AREA,AREA,
                                                   *tensor.diagonal(),tensor[0,1],tensor[2,0],tensor[1,2]]}]
                fixture = {"kind":"swsRestraintTypeFixed","at":"start","dofs":list(range(6))}
                if angle:
                    fixture["axis_direction"] = axis.tolist()
                definition["boundaries"] = [{"Name":"Anchor","State":0,"Type":2,"selected":[{"nodes":[1]}],
                    "parameters":{"kind":"restraint","restraint_type":fixture["kind"],"translation":[0]*3,"rotation":[0]*3}}]
                write(native/"definition.json",definition)
                config = {"section_width_m":WIDTH,"mode_count":4,"mode_family":"bending","rigid_modes":0,
                          "supports":{"Anchor":fixture}}
                modes, _ = solve_beam(native,native/"solve",config)
                spectra.append([mode["hz"] for mode in modes])
                if angle:
                    fixture["axis_direction"] = (-axis).tolist()
                    with self.assertRaisesRegex(ValueError, "does not match the input joints"):
                        solve_beam(native,native/"reversed",config)
                    fixture["axis_direction"] = [0, 0, 1]
                    with self.assertRaisesRegex(ValueError, "does not follow the measured beam centerline"):
                        solve_beam(native,native/"off-axis",config)
            np.testing.assert_allclose(*spectra, rtol=1e-6)

    def test_same_area_rectangular_beam_has_incompatible_polar_inertia(self):
        with TemporaryDirectory() as folder:
            native = Path(folder)
            config = settings()
            make_native(native, 2, config)
            definition_file = native/"definition.json"
            definition = read(definition_file)
            # 10 by 40 mm has the area of the 20 mm square.
            definition["solid_geometry"][0]["unit_density_mass_properties"][6] = (40*10**3+10*40**3)/12e12
            definition_file.unlink()
            write(definition_file, definition)
            with self.assertRaisesRegex(ValueError, "polar inertia"):
                native_line_data(native, config)

    def test_equal_area_and_polar_inertia_ellipse_has_wrong_bending_inertias(self):
        with TemporaryDirectory() as folder:
            native = Path(folder)
            config = settings()
            make_native(native, 2, config)
            definition_file = native/"definition.json"
            definition = read(definition_file)
            product = AREA/math.pi
            sum_squares = 8*SECTION_INERTIA/AREA
            a = (math.sqrt(sum_squares + 2*product) + math.sqrt(sum_squares - 2*product))/2
            b = product/a
            iy, iz = AREA*b*b/4, AREA*a*a/4
            self.assertAlmostEqual(math.pi*a*b, AREA, places=15)
            self.assertAlmostEqual(iy + iz, 2*SECTION_INERTIA, places=15)
            self.assertAlmostEqual(iy*1e12, 9375.57, places=2)
            self.assertAlmostEqual(iz*1e12, 17291.10, places=2)

            for angle in (0, math.pi/4):
                with self.subTest(angle=angle):
                    # At 45 degrees the transverse diagonal entries agree, while the products split the principal values.
                    cosine, sine = math.cos(angle), math.sin(angle)
                    yy = AREA/12 + cosine**2*iy + sine**2*iz
                    zz = AREA/12 + sine**2*iy + cosine**2*iz
                    yz = cosine*sine*(iy-iz)
                    perimeter = 4*a*ellipe(1 - (b/a)**2)
                    definition["solid_geometry"][0]["unit_density_mass_properties"] = [
                        .5, 0, Z, AREA, perimeter + 2*AREA, AREA, iy+iz, yy, zz, 0, 0, yz]
                    definition_file.unlink()
                    write(definition_file, definition)
                    with self.assertRaisesRegex(ValueError, "principal bending inertias"):
                        native_line_data(native, config)

    def test_equal_principal_inertias_do_not_validate_a_circular_section(self):
        with TemporaryDirectory() as folder:
            native = Path(folder)
            config = settings()
            make_native(native, 2, config)
            definition_file = native/"definition.json"
            definition = read(definition_file)
            sum_squares = 4*SECTION_INERTIA/AREA
            outer = math.sqrt((sum_squares + AREA/math.pi)/2)
            inner = math.sqrt((sum_squares - AREA/math.pi)/2)
            # This annulus matches the square's area and both bending moments.
            definition["solid_geometry"][0]["unit_density_mass_properties"][4] = 2*math.pi*(outer + inner) + 2*AREA
            definition_file.unlink()
            write(definition_file, definition)
            with self.assertRaisesRegex(ValueError, "square section perimeter"):
                native_line_data(native, config)

    def test_rotated_square_members_keep_the_section_constants(self):
        with TemporaryDirectory() as folder:
            native = Path(folder)
            config = settings()
            make_native(native, 4, config)
            *_, constants, _ = native_line_data(native, config)
            rotation = np.array([[.6, -.8, 0], [.48, .36, -.8], [.64, .48, .6]])
            translation = np.array([.3, -.7, 1.4])
            mesh = native/"mesh-reopened/nodes.csv"
            with mesh.open(newline="", encoding="utf-8") as stream:
                header, *nodes = csv.reader(stream)
            with mesh.open("w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(header)
                for node, *coordinates in nodes:
                    writer.writerow([node, *(rotation @ np.asarray(coordinates, dtype=float) + translation)])
            receipt_file = native/"modal-run.json"
            receipt = read(receipt_file)
            receipt["reopened"]["nodes_sha256"] = digest(mesh)
            receipt_file.unlink()
            write(receipt_file, receipt)

            definition_file = native/"definition.json"
            definition = read(definition_file)
            for body in definition["solid_geometry"]:
                properties = body["unit_density_mass_properties"]
                xx, yy, zz, xy, zx, yz = properties[6:]
                tensor = rotation @ np.array([[xx, xy, zx], [xy, yy, yz], [zx, yz, zz]]) @ rotation.T
                properties[:3] = (rotation @ properties[:3] + translation).tolist()
                properties[6:] = [*tensor.diagonal(), tensor[0, 1], tensor[2, 0], tensor[1, 2]]
            definition_file.unlink()
            write(definition_file, definition)
            *_, rotated_constants, _ = native_line_data(native, config)
            np.testing.assert_allclose(rotated_constants, constants, rtol=1e-12)

    def test_benchmark_keeps_full_order_and_cross_mesh_subspaces(self):
        config = settings()
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            runs = []
            for scale, count in ((1.0, 6), (0.75, 9)):
                name = f"level-{count}"
                make_native(root/name/"native", count, config)
                solve_level(root/name, config, "beam")
                runs.append({"series": name, "study_id": "frequency", "engine": "beam", "scale": scale})
            full = read(root/"level-9/beam/spectrum.json")
            self.assertEqual(full["node_count"], 37)
            self.assertEqual(full["constraints"]["1"], [2, 3, 4])
            self.assertEqual([row["family"] for row in full["modes"]], ["xy"]*4 + ["normal"]*4 + ["xy"]*4)
            first = math.pi/2 * math.sqrt(E*WIDTH**2/(12*DENSITY))
            self.assertAlmostEqual(full["modes"][0]["hz"]/first, 1.0, places=4)
            legacy = dict(config)
            for key in ("mode_family", "shape_points_m", "xy_subspace_mac_min"):
                del legacy[key]
            old_modes, _ = solve_beam(root/"level-9/native", root/"legacy", legacy)
            self.assertNotIn("family", old_modes[0])
            np.testing.assert_allclose([row["hz"] for row in old_modes],
                                       [row["hz"] for row in full["modes"]], rtol=1e-7)
            card = {"studies": [{"name": "frequency", "calculation": dict(config, engine="beam")}],
                    "metrics": [{"key": "two", "study_id": "frequency", "modes": [10, 11]}],
                    "frequency_mesh_relative": 0.02, "translation_constraint_relative": 1e-8}
            result, = measured(card, runs, root)
            self.assertEqual(result["levels"][-1]["xy_orders"], [6, 7])
            self.assertEqual(len(result["levels"][-1]["individual_frequencies"]), 2)
            self.assertTrue(result["mesh_gate"])
            self.assertTrue(result["xy_subspace_gate"])
            self.assertGreater(min(result["xy_subspace"]["mac"]), 0.999)
            card["metrics"][0]["modes"] = [5]
            with self.assertRaisesRegex(ValueError, "outside the XY family"):
                measured(card, runs, root)

    def test_beam_only_run_verifies_and_pairs_without_calculix(self):
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            inputs, attempt = root/"approved", root/"attempt"
            inputs.mkdir()
            source = inputs/"part.sldprt"
            source.write_bytes(b"approved beam geometry fixture")
            study = {"id":"Frequency","name":"Frequency","configuration":"Fixture","calculation":dict(settings(),engine="beam")}
            card = {"task_id":"beam_case","model":source.name,"model_sha256":digest(source),"studies":[study],
                    "metrics":[{"key":"first","study_id":"Frequency","modes":[1]}],
                    "frequency_mesh_relative":.02,"translation_constraint_relative":1e-8,
                    "solver_method":"independent beam","design_revision":"r2","run_id":"beam-r2"}
            write(inputs/"task.json",card)
            write(inputs/"input-manifest.json",{"files":[{"path":path.name,"sha256":digest(path),"bytes":path.stat().st_size}
                                                          for path in (source,inputs/"task.json")]})

            def fixture_native(request, native, _log):
                approved = read(request)
                make_native(native,6 if approved["mesh_scale"]==1 else 9,study["calculation"])
                shutil.copytree(native/"mesh-reopened",native/"mesh-live")
                write(native/"request.json",approved)
                summary_file = native/"modal-run.json"
                summary = read(summary_file)
                summary.update(study=study["name"],configuration=study["configuration"],
                               source_sha256=card["model_sha256"],mesh_scale=approved["mesh_scale"],
                               native_solver_invoked=False)
                summary_file.unlink()
                write(summary_file,summary)
                definition_file = native/"definition.json"
                definition = read(definition_file)
                definition.update(study=study["name"],configuration=study["configuration"],
                                  contact={"global_contact":"free","local_sets":0})
                for boundary in definition["boundaries"]:
                    support = study["calculation"]["supports"][boundary["Name"]]
                    boundary["selected"] = [{"nodes":None,"geometry":{"kind":"vertex","xyz_m":point}}
                                            for point in support["points_m"]]
                definition_file.unlink()
                write(definition_file,definition)

            receipt = root/"verification.json"
            with patch("modal_benchmark.native_mesh",side_effect=fixture_native), \
                 patch("modal_benchmark.approved_solver",side_effect=AssertionError("CCX was consulted for a beam")):
                compute(inputs,attempt,[1.0,.75],[])
                original_journal = (attempt/"runs.json").read_bytes()
                with patch("modal_benchmark.native_mesh", side_effect=AssertionError("An unchanged level was re-meshed")):
                    compute(inputs,attempt,[1.0,.75],[])
                task = inputs/"task.json"
                original_task = task.read_bytes()
                revised = read(task)
                revised["studies"][0]["calculation"]["section_width_m"] *= 1.1
                write(task,revised)
                with self.assertRaisesRegex(ValueError,"calculation settings"):
                    compute(inputs,attempt,[1.0,.75],[])
                with self.assertRaisesRegex(ValueError,"calculation settings"):
                    seal(inputs,attempt)
                revised["studies"][0]["name"] = "Other Frequency"
                write(task,revised)
                with self.assertRaisesRegex(ValueError,"Native request differs"):
                    compute(inputs,attempt,[1.0,.75],[])
                self.assertEqual((attempt/"runs.json").read_bytes(),original_journal)
                self.assertFalse((attempt/"case-result.json").exists())
                task.write_bytes(original_task)
                seal(inputs,attempt)
                with self.assertRaisesRegex(ValueError,"already sealed"):
                    compute(inputs,attempt,[1.0,.75],[])
                verify(inputs,attempt,digest(attempt/"case-result.json"),"independent-fixture",receipt)

            result = read(receipt)
            self.assertTrue(result["physical_checks_passed"])
            self.assertTrue(result["checks"]["modal_xy_subspaces"])
            self.assertEqual(result["input_manifest_sha256"],digest(inputs/"input-manifest.json"))
            observation = result["observations"]["first"]
            reference_value = math.pi/2 * math.sqrt(E*WIDTH**2/(12*DENSITY))
            ref = {key:observation[key] for key in ("model","load_case","metric")}
            ref.update(value=reference_value,source="pinned beam analytical control",tolerance={"absolute":.1,"relative":0.0,"unit":"Hz","source":"fixture allowance"})
            reference = root/"reference.json"
            write(reference,{"schema_version":1,"task_id":"beam_case","metrics":{"first":ref}})
            output = root/"comparison.json"
            cli = [sys.executable,"-B",str(Path(__file__).with_name("grade.py")),"compare-metrics",
                   "--verification",str(receipt),"--verification-sha256",digest(receipt),"--reference",str(reference),
                   "--reference-sha256",digest(reference),"--output",str(output)]
            completed = subprocess.run(cli,check=False,capture_output=True,text=True)
            self.assertEqual(completed.returncode,0,completed.stdout+completed.stderr)
            self.assertEqual(read(output)["compliance"],"met")

    def test_shared_joint_requires_explicit_valence_and_aligned_axes(self):
        config = settings()
        with TemporaryDirectory() as temp:
            native = Path(temp)
            make_native(native, 2, config)
            definition, points, rows, *_ = native_line_data(native, config)
            incomplete = copy.deepcopy(config)
            del incomplete["supports"]["Center"]["joint_valence"]
            with self.assertRaisesRegex(ValueError, "multi-member support"):
                fixed_degrees(definition, points, rows, incomplete)
            incomplete["supports"]["Center"]["joint_valence"] = 3
            with self.assertRaisesRegex(ValueError, "4 incident elements, expected 3"):
                fixed_degrees(definition, points, rows, incomplete)
            definition["boundaries"][0]["reference"]["plane_transform"][:9] = [0, 1, 0, 1, 0, 0, 0, 0, 1]
            with self.assertRaisesRegex(ValueError, "aligned with global axes"):
                fixed_degrees(definition, points, rows, config)

    def test_full_spectrum_uses_rotated_fixture_components(self):
        local = settings()
        for key in ("mode_family", "shape_points_m", "xy_subspace_mac_min"):
            del local[key]
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for name, basis, dofs in (
                    ("quarter_turn", [0, 0, -1, 0, 1, 0, 1, 0, 0], [0, 4, 5]),
                    ("cyclic", [0, 1, 0, 0, 0, 1, 1, 0, 0], [0, 4, 5])):
                with self.subTest(frame=name):
                    rotated, aligned = root/name, root/(name + "_global")
                    expected = copy.deepcopy(local)
                    expected["supports"]["Center"]["dofs"] = dofs
                    make_native(rotated, 6, local)
                    make_native(aligned, 6, expected)
                    path = rotated/"definition.json"
                    definition = read(path)
                    center = next(row for row in definition["boundaries"] if row["Name"] == "Center")
                    center["reference"]["plane_transform"][:9] = basis
                    write(path, definition)
                    actual, _ = solve_beam(rotated, rotated/"solved", local)
                    control, _ = solve_beam(aligned, aligned/"solved", expected)
                    self.assertEqual(read(rotated/"solved/spectrum.json")["constraints"]["1"], dofs)
                    np.testing.assert_allclose([m["hz"] for m in actual], [m["hz"] for m in control], rtol=1e-8)
    def test_oblique_fixtures_preserve_spectrum_under_rigid_rotation(self):
        config = settings()
        for key in ("mode_family", "shape_points_m", "xy_subspace_mac_min"):
            del config[key]
        c, s = math.cos(0.61), math.sin(0.61)
        rotation = np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])
        offset = np.array([0.4, -0.3, 0.1])
        with TemporaryDirectory() as temp:
            aligned, oblique = Path(temp)/"aligned", Path(temp)/"rotated"
            make_native(aligned, 6, config)
            shutil.copytree(aligned, oblique)
            control, _ = solve_beam(aligned, aligned/"solved", config)
            path = oblique/"mesh-reopened/nodes.csv"
            table = np.loadtxt(path, delimiter=",", skiprows=1)
            table[:, 1:] = table[:, 1:] @ rotation + offset
            np.savetxt(path, table, delimiter=",", header="id,x_m,y_m,z_m", comments="",
                       fmt=["%d", "%.17g", "%.17g", "%.17g"])
            receipt = read(oblique/"modal-run.json")
            receipt["reopened"]["nodes_sha256"] = digest(path)
            write(oblique/"modal-run.json", receipt)
            definition = read(oblique/"definition.json")
            for body in definition["solid_geometry"]:
                properties = body["unit_density_mass_properties"]
                properties[:3] = (np.asarray(properties[:3]) @ rotation + offset).tolist()
                inertia = rotation.T @ np.diag(properties[6:9]) @ rotation
                properties[6:] = [*inertia.diagonal(), inertia[0, 1], inertia[2, 0], inertia[1, 2]]
            for boundary in definition["boundaries"]:
                boundary["reference"]["plane_transform"][:9] = rotation.ravel().tolist()
            write(oblique/"definition.json", definition)
            for fixture in config["supports"].values():
                fixture["points_m"] = (np.asarray(fixture["points_m"]) @ rotation + offset).tolist()
            actual, signatures = solve_beam(oblique, oblique/"solved", config)
            np.testing.assert_allclose([item["hz"] for item in actual], [item["hz"] for item in control], rtol=1e-8)
            self.assertLess(max(item["translation_constraint_residual"] for item in signatures.values()), 1e-12)
            evidence = read(oblique/"solved/spectrum.json")
            np.testing.assert_allclose(evidence["oblique_constraints_global"]["1"],
                                       [[*rotation[2], 0, 0, 0], [0, 0, 0, *rotation[0]]])

    def test_native_selection_must_cover_exactly_the_approved_joints(self):
        config = settings()
        with TemporaryDirectory() as temp:
            native = Path(temp)
            make_native(native, 6, config)
            path = native/"definition.json"
            definition = read(path)
            pins = next(row for row in definition["boundaries"] if row["Name"] == "Pins")
            points = config["supports"]["Pins"]["points_m"]
            pins["selected"] = [{"nodes": [7]}, *[{"nodes": None, "geometry": {"kind": "vertex", "xyz_m": point}}
                                                for point in points[1:3]]]
            write(path, definition)
            with self.assertRaisesRegex(ValueError, r"Missing nodes: \[25\]"):
                solve_beam(native, native/"bad", config)
            config["supports"]["Pins"]["points_m"] = points[:3]
            solve_beam(native, native/"three", config)
            self.assertNotIn("25", read(native/"three/spectrum.json")["constraints"])
            pins["selected"].append({"nodes": None})
            write(path, definition)
            with self.assertRaisesRegex(ValueError, "Incomplete native beam joint evidence"):
                solve_beam(native, native/"unresolved", config)

    def test_declared_subspace_gate_requires_stations_before_meshing(self):
        with TemporaryDirectory() as temp:
            inputs = Path(temp)
            calculation = dict(settings(), engine="beam")
            del calculation["shape_points_m"]
            card = {"studies": [{"name": "Frequency", "calculation": calculation}],
                    "metrics": [{"key": "first", "study_id": "Frequency", "modes": [1]}]}
            write(inputs/"task.json", card)
            untouched = inputs/"attempt"
            with self.assertRaisesRegex(ValueError, "shape_points_m"):
                compute(inputs, untouched, [1.0, .75], [])
            self.assertFalse(untouched.exists())
            with self.assertRaisesRegex(ValueError, "shape_points_m"):
                measured(card, [], untouched)

    def test_degenerate_subspace_is_independent_of_basis(self):
        points = [[0, 0, 0], [1, 0, 0]]
        original = {"points_m": points, "translations": {"7": [[1, 0], [0, 0]], "8": [[0, 1], [0, 0]]}}
        rotated = {"points_m": points, "translations": {"7": [[1, 1], [0, 0]], "8": [[1, -1], [0, 0]]}}
        np.testing.assert_allclose(xy_subspace_alignment(original, rotated, [7, 8])["mac"], [1, 1], atol=1e-12)
        rotated["translations"]["8"] = [[0, 0], [1, 0]]
        np.testing.assert_allclose(xy_subspace_alignment(original, rotated, [7, 8])["mac"], [1, 0], atol=1e-12)
        rotated["translations"]["8"] = rotated["translations"]["7"]
        with self.assertRaisesRegex(ValueError, "does not span"):
            xy_subspace_alignment(original, rotated, [7, 8])


if __name__ == "__main__":
    unittest.main()
