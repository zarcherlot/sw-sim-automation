import math
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon, BRepBuilderAPI_Transform
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pln, gp_Pnt, gp_Trsf, gp_Vec
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
except ImportError:
    raise unittest.SkipTest("The optional Open CASCADE Python binding is unavailable")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/solidworks-static/scripts"))
from step_sections import measure


class SectionMeasurements(unittest.TestCase):
    def transfer(self, shape, **options):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.step"
            writer = STEPControl_Writer()
            self.assertEqual(writer.Transfer(shape, STEPControl_AsIs), IFSelect_RetDone)
            self.assertEqual(writer.Write(str(path)), IFSelect_RetDone)
            if "direction" in options:
                return measure(path, fractions=[0.25, 0.5, 0.75], **options)
            return measure(path, "X", stations_mm=[15], **options)

    def test_offset_rotated_solid_has_centroidal_tensor(self):
        box = BRepPrimAPI_MakeBox(gp_Pnt(10, 20, 30), 10, 4, 3).Shape()
        tr = gp_Trsf()
        tr.SetRotation(gp_Ax1(gp_Pnt(15, 22, 31.5), gp_Dir(1, 0, 0)), math.pi / 6)
        rotated = BRepBuilderAPI_Transform(box, tr, True).Shape()
        result = self.transfer(rotated)
        self.assertEqual(result["solid_count"], 1)
        self.assertAlmostEqual(result["solid_volumes_mm3"][0], 120, places=6)
        section = result["sections"][0]
        self.assertEqual(section["station_mm"], 15)
        self.assertEqual(len(section["curves"]), 4)
        props = section["solid_material_sections"][0]
        for actual, expected in zip(props["centroid_mm"], [15, 22, 31.5]):
            self.assertAlmostEqual(actual, expected, places=6)
        self.assertAlmostEqual(props["area_mm2"], 12, places=6)
        matrix = props["centroidal_inertia_tensor_mm4"]
        for i, expected in enumerate([25, 10.75, 14.25]):
            self.assertAlmostEqual(matrix[i][i], expected, places=6)
        self.assertAlmostEqual(matrix[1][2], -7 * math.sqrt(3) / 4, places=6)

    def test_hollow_section_excludes_inner_void(self):
        outer = BRepPrimAPI_MakeBox(gp_Pnt(10, 20, 30), 10, 4, 3).Shape()
        inner = BRepPrimAPI_MakeBox(gp_Pnt(9, 21, 31), 12, 2, 1).Shape()
        result = self.transfer(BRepAlgoAPI_Cut(outer, inner).Shape())
        props = result["sections"][0]["solid_material_sections"][0]
        self.assertAlmostEqual(props["area_mm2"], 10, places=6)
        self.assertAlmostEqual(props["centroidal_inertia_tensor_mm4"][1][1], 9 - 2/12, places=6)

    def test_trimmed_circle_radius_in_whole_and_per_face_sections(self):
        axis = gp_Ax2(gp_Pnt(10, 20, 30), gp_Dir(1, 0, 0))
        half_cylinder = BRepPrimAPI_MakeCylinder(axis, 3.25, 10, math.pi).Shape()
        section = self.transfer(half_cylinder, per_face=True)["sections"][0]
        by_face = [curve for face in section["per_face_sections"] for curve in face["curves"]]
        for curves in (section["curves"], by_face):
            self.assertEqual({c["type"] for c in curves}, {"GeomAbs_Circle", "GeomAbs_Line"})
            for curve in curves:
                if curve["type"] == "GeomAbs_Circle":
                    self.assertAlmostEqual(curve["radius_mm"], 3.25, places=7)
                else:
                    self.assertNotIn("radius_mm", curve)

    def test_inch_source_transfers_in_millimetres(self):
        writer = STEPControl_Writer()
        prior = Interface_Static.CVal_s("write.step.unit")
        try:
            self.assertTrue(Interface_Static.SetCVal_s("write.step.unit", "INCH"))
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "inch.step"
                box = BRepPrimAPI_MakeBox(25.4, 50.8, 12.7).Shape()
                self.assertEqual(writer.Transfer(box, STEPControl_AsIs), IFSelect_RetDone)
                self.assertEqual(writer.Write(str(path)), IFSelect_RetDone)
                self.assertIn("CONVERSION_BASED_UNIT('INCH'", path.read_text())
                result = measure(path, "X", stations_mm=[12.7])
        finally:
            Interface_Static.SetCVal_s("write.step.unit", prior)
        for actual, expected in zip(result["bounding_box_mm"], [0, 0, 0, 25.4, 50.8, 12.7]):
            self.assertAlmostEqual(actual, expected, places=6)
        self.assertAlmostEqual(result["sections"][0]["solid_material_sections"][0]["area_mm2"],
                               50.8 * 12.7, places=6)

    def test_sheet_section_is_geometry_only(self):
        plane = gp_Pln(gp_Pnt(10, 0, 0), gp_Dir(0, 0, 1))
        face = BRepBuilderAPI_MakeFace(plane, 0, 10, 0, 5).Face()
        result = self.transfer(face)
        self.assertEqual(result["solid_count"], 0)
        section = result["sections"][0]
        self.assertEqual(section["solid_material_sections"], [])
        self.assertEqual(len(section["curves"]), 1)
        self.assertAlmostEqual(section["curves"][0]["length_mm"], 5, places=6)

    def test_face_cross_check_preserves_distinct_source_faces(self):
        block = BRepPrimAPI_MakeBox(gp_Pnt(10, 20, 30), 10, 4, 3).Shape()
        section = self.transfer(block, per_face=True)["sections"][0]
        rows = section["per_face_sections"]
        self.assertEqual(len({row["source_face"] for row in rows}), 4)
        self.assertAlmostEqual(sum(c["length_mm"] for row in rows for c in row["curves"]), 14)
        self.assertAlmostEqual(sum(c["length_mm"] for c in section["curves"]), 14)

    def test_oblique_sections_use_projected_geometry_bounds(self):
        tr = gp_Trsf()
        tr.SetRotation(gp_Ax1(gp_Pnt(4, -3, 9), gp_Dir(0, 1, 1)), 0.63)
        box = BRepPrimAPI_MakeBox(gp_Pnt(10, 20, 30), 10, 4, 3).Shape()
        rotated = BRepBuilderAPI_Transform(box, tr, True).Shape()
        normal = gp_Vec(1, 0, 0).Transformed(tr)
        result = self.transfer(rotated, direction=normal.Coord(), per_face=True)
        start = gp_Vec(*gp_Pnt(10, 20, 30).Transformed(tr).Coord()).Dot(normal)
        for actual, expected in zip(result["station_range_mm"], [start, start+10]):
            self.assertAlmostEqual(actual, expected, places=6)
        for section in result["sections"]:
            self.assertAlmostEqual(section["station_mm"], start + 10*section["fraction"], places=6)
            props, = section["solid_material_sections"]
            self.assertAlmostEqual(props["area_mm2"], 12, places=6)
            self.assertAlmostEqual(gp_Vec(*props["centroid_mm"]).Dot(normal), section["station_mm"], places=6)


class StationComparison(unittest.TestCase):
    def compare_beams(self, slope, offset=0, short_range=(3, 7), fractions=(.2, .5, .8), angle=0):
        try:
            from compare_step_sections import compare
        except ImportError:
            self.skipTest("The optional NumPy/SciPy dependencies are unavailable")

        transform = gp_Trsf()
        transform.SetRotation(gp_Ax1(gp_Pnt(), gp_Dir(0, 1, 1)), angle)

        def export(path, lo, hi, shift):
            profile = BRepBuilderAPI_MakePolygon()
            for x, y in [(lo, shift), (hi, shift), (hi, shift + 2 + slope*hi), (lo, shift + 2 + slope*lo)]:
                profile.Add(gp_Pnt(x, y, 0))
            profile.Close()
            beam = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(profile.Wire()).Face(), gp_Vec(0, 0, 1)).Shape()
            if angle:
                beam = BRepBuilderAPI_Transform(beam, transform, True).Shape()
            writer = STEPControl_Writer()
            self.assertEqual(writer.Transfer(beam, STEPControl_AsIs), IFSelect_RetDone)
            self.assertEqual(writer.Write(str(path)), IFSelect_RetDone)

        with tempfile.TemporaryDirectory() as directory:
            long, short = (Path(directory) / name for name in ("long.step", "short.step"))
            export(long, 0, 10, 0)
            export(short, *short_range, offset)
            direction = gp_Vec(1, 0, 0).Transformed(transform).Coord() if angle else None
            return compare(long, short, None if angle else "X", [0, 10], short_range, fractions,
                           .0001, .25, .001, per_face=True, direction=direction)

    def test_taper_recovers_unique_physical_stations(self):
        result = self.compare_beams(slope=.2)
        self.assertEqual(result["status"], "unique")
        self.assertEqual(result["compatible_maps"], ["aligned_centers"])
        center = next(row for row in result["candidates"] if row["name"] == "aligned_centers")
        self.assertEqual(center["equivalent_maps"], ["same_coordinates"])
        self.assertEqual(center["mapped_short_ends_in_long_mm"], {"aligned_centers": [3, 7], "same_coordinates": [3, 7]})
        self.assertLess(center["max_mm"], 1e-9)

    def test_oblique_taper_recovers_the_same_unique_mapping(self):
        result = self.compare_beams(slope=.2, angle=.63)
        self.assertEqual(result["compatible_maps"], ["aligned_centers"])
        self.assertEqual(self.compare_beams(slope=.2, angle=.63, offset=.2)["status"], "no_match")

    def test_matching_interior_stations_can_leave_an_end_outside_long_span(self):
        result = self.compare_beams(slope=.2, short_range=(-1, 4), fractions=(.3, .5, .8))
        self.assertEqual(result["compatible_maps"], ["same_coordinates"])
        candidate = next(row for row in result["candidates"] if row["name"] == "same_coordinates")
        self.assertEqual(candidate["mapped_short_ends_in_long_mm"]["same_coordinates"], [-1, 4])

    def test_prismatic_sections_preserve_ambiguity(self):
        result = self.compare_beams(slope=0)
        self.assertEqual(result["status"], "ambiguous")
        self.assertGreater(len(result["compatible_maps"]), 1)
        reverse = next(row for row in result["candidates"] if row["name"] == "normalized_span_reversed")
        self.assertEqual(reverse["mapped_short_ends_in_long_mm"]["normalized_span_reversed"], [10, 0])
        self.assertEqual(self.compare_beams(slope=0, offset=.2)["status"], "no_match")


class BeamGravity(unittest.TestCase):
    def test_virtual_work_for_linearly_varying_self_weight(self):
        try:
            from beam_gravity import predict
        except ImportError:
            self.skipTest("The bending check requires NumPy")
        length, young, density, gravity = 100.0, 200000.0, 7850.0, 9.80665
        base, slope, inertia = 12.0, 0.02, 9.0
        sections = []
        for station in (0, length):
            props = {"area_mm2": base + slope * station,
                     "centroidal_inertia_tensor_mm4": [[25, 0, 0], [0, inertia, 0], [0, 0, 16]]}
            sections.append({"station_mm": station, "solid_material_sections": [props]})
        data = {"sha256": "control", "length_unit": "mm", "axis": "X",
                "solid_count": 1, "sections": sections}
        scale = density * gravity * 1e-9
        for fixed, free, start_area, gradient in [(0, length, base, slope),
                                                   (length, 0, base + slope * length, -slope)]:
            reading = predict(data, fixed, free, young, density, [0, 0, -gravity])["quadrature_256"]
            deflection = scale * (start_area * length**4 / 8 + gradient * 11 * length**5 / 120) / (young * inertia)
            self.assertAlmostEqual(reading["deflection_along_gravity_mm"] / deflection, 1, places=7)
            weight = scale * (base * length + slope * length**2 / 2)
            self.assertAlmostEqual(reading["weight_N"], weight, places=9)
            moment = scale * (start_area * length**2 / 2 + gradient * length**3 / 3)
            self.assertAlmostEqual(reading["root_bending_moment_Nmm"], moment, places=7)

    def test_oblique_self_weight_uses_the_rotated_tensor_and_station_direction(self):
        try:
            import numpy as np
            from beam_gravity import predict
        except ImportError:
            self.skipTest("The bending check requires NumPy")
        tensor = np.array([[25, 0, 0], [0, 9, 2], [0, 2, 16]])
        c, s = math.cos(.63), math.sin(.63)
        rotation = np.array([[c, 0, -s], [0, 1, 0], [s, 0, c]])

        def solve(axis, normal, inertia, gravity, origin):
            sections = [{"station_mm": origin + distance, "solid_material_sections": [
                {"area_mm2": 12, "centroidal_inertia_tensor_mm4": inertia.tolist()}
            ]} for distance in [0, 100]]
            data = {"sha256": "control", "length_unit": "mm", "axis": axis,
                    "section_direction": normal, "solid_count": 1, "sections": sections}
            return predict(data, origin, origin + 100, 200000., 7850., gravity)["quadrature_256"]

        gravity = np.array([0, 0, -9.81])
        aligned = solve("X", None, tensor, gravity, 0)
        rotated = solve(None, rotation[0], rotation.T @ tensor @ rotation, gravity @ rotation, 8)
        for key, value in aligned.items():
            self.assertAlmostEqual(rotated[key], value, places=12)

    def test_sparse_end_stations_require_an_explicit_extension(self):
        from beam_gravity import predict

        props = {"area_mm2":12.0,"centroidal_inertia_tensor_mm4":[[25,0,0],[0,9,0],[0,0,16]]}
        data = {"sha256":"fixture","length_unit":"mm","axis":"X","solid_count":1,
                "sections":[{"station_mm":x,"solid_material_sections":[props]} for x in (10,95)]}
        args = (data,0,100,200000,7850,[0,0,-9.80665])
        for allowance in ((0,0),(10,4.9)):
            with self.subTest(allowance=allowance), self.assertRaisesRegex(ValueError,"do not cover"):
                predict(*args,end_extension_mm=allowance)
        reading = predict(*args,end_extension_mm=(10,5))
        self.assertGreater(reading["quadrature_256"]["deflection_along_gravity_mm"],0)

    def test_uniform_midsurface_weight_and_flexure(self):
        from beam_gravity import predict
        sections = []
        for x in (0, 100):
            corners = [[x, 10, 10], [x, 0, 10], [x, 0, -10], [x, 10, -10]]
            curves = [{"points_mm": [a, b]} for a, b in zip(corners, corners[1:])]
            sections.append({"station_mm": x, "curves": curves})
        data = {"axis": "X", "length_unit": "mm", "sha256": "control", "solid_count": 0,
                "shell_count_including_solid_boundaries": 1, "sections": sections}
        result = predict(data, 0, 100, 210000, 7850, [0, 0, -9.80665], True)
        self.assertAlmostEqual(result["effective_line_inertias_mm3"][0], 8000/3)
        reading = result["quadrature_256"]
        self.assertAlmostEqual(reading["weight_per_thickness_N_per_mm"], 0.30792881, places=8)
        self.assertAlmostEqual(reading["deflection_along_gravity_mm"], 6.8734109375e-5, places=12)
        sections[0]["curves"].pop(1)
        with self.assertRaisesRegex(ValueError, "disconnected"):
            predict(data, 0, 100, 210000, 7850, [0, 0, -9.80665], True)

    def test_rotated_and_reversed_channel_preserves_bending(self):
        from beam_gravity import predict
        import numpy as np

        def solve(axis, fixed, free):
            sections = []
            for station in (0, 100):
                points = np.array([[station,10,10],[station,0,10],[station,0,-10],[station,10,-10]])
                if axis == "Z":
                    points = points[:, [2,1,0]] * [-1,1,1]
                sections.append({"station_mm":station,
                                 "curves":[{"points_mm":[a,b]} for a,b in zip(points,points[1:])]})
            data = {"axis":axis,"length_unit":"mm","sha256":"control","solid_count":0,
                    "shell_count_including_solid_boundaries":1,"sections":sections}
            return predict(data,fixed,free,210000,7850,[0,-9.80665,0],True)

        base = solve("X", 0, 100)
        reference = base["quadrature_256"]["deflection_along_gravity_mm"]
        for result, expected in [(base,[0,0,-1]), (solve("Z",0,100),[1,0,0]), (solve("X",100,0),[0,0,1])]:
            self.assertAlmostEqual(result["quadrature_256"]["deflection_along_gravity_mm"], reference, places=12)
            np.testing.assert_allclose(result["direction_basis_global"]["longitudinal_cross_gravity"], expected)


if __name__ == "__main__":
    unittest.main()
