"""Measure a STEP model and optional transverse sections in millimetres.

Requires cadquery-ocp-novtk (or cadquery-ocp). Output is independent of SOLIDWORKS.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path

from OCP.Bnd import Bnd_Box
from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Section
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_Transform
from OCP.BRepGProp import BRepGProp
from OCP.GCPnts import GCPnts_QuasiUniformDeflection
from OCP.GeomAbs import GeomAbs_Circle
from OCP.GProp import GProp_GProps
from OCP.gp import gp_Ax3, gp_Dir, gp_Pln, gp_Pnt, gp_Trsf
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPControl import STEPControl_Reader
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_FORWARD, TopAbs_SHELL, TopAbs_SOLID, TopAbs_VERTEX
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS


as_edge = getattr(TopoDS, "Edge_s", None) or TopoDS.Edge
as_face = getattr(TopoDS, "Face_s", None) or TopoDS.Face
as_vertex = getattr(TopoDS, "Vertex_s", None) or TopoDS.Vertex


class ShapeIndex:
    def __init__(self, shapes=()):
        self.shapes = []
        self.groups = {}
        for shape in shapes:
            self.add(shape)

    def find(self, shape):
        key = hash(shape.Oriented(TopAbs_FORWARD))
        return next((i for i in self.groups.get(key, ()) if self.shapes[i].IsSame(shape)), None)

    def add(self, shape):
        index = self.find(shape)
        if index is None:
            index = len(self.shapes)
            self.shapes.append(shape)
            key = hash(shape.Oriented(TopAbs_FORWARD))
            self.groups.setdefault(key, []).append(index)
        return index


def shape_occurrences(shape, kind):
    if shape.ShapeType() == kind:
        yield shape
        return
    explorer = TopExp_Explorer(shape, kind)
    while explorer.More():
        yield explorer.Current()
        explorer.Next()


def items(shape, kind):
    return ShapeIndex(shape_occurrences(shape, kind)).shapes


def bounds(shape):
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    return None if box.IsVoid() else [*box.CornerMin().Coord(), *box.CornerMax().Coord()]


def section_properties_data(properties):
    centre = properties.CentreOfMass()
    matrix = properties.MatrixOfInertia()
    return {
        "area_mm2": properties.Mass(),
        "centroid_mm": list(centre.Coord()),
        "centroidal_inertia_tensor_mm4": [
            [matrix.Value(i, j) for j in range(1, 4)] for i in range(1, 4)
        ],
    }


def material_sections(solids, plane, half_span):
    face = BRepBuilderAPI_MakeFace(plane, -half_span, half_span, -half_span, half_span).Face()
    material = []
    for body_id, solid in enumerate(solids, start=1):
        cut = BRepAlgoAPI_Common(solid, face)
        if not cut.IsDone():
            raise RuntimeError(f"Solid/plane intersection failed for body {body_id}")
        for part in items(cut.Shape(), TopAbs_FACE):
            properties = GProp_GProps()
            BRepGProp.SurfaceProperties_s(part, properties, 1e-8)
            if properties.Mass() > 0:
                material.append({"body": body_id, **section_properties_data(properties)})
    return material


def intersection(shape, plane, station):
    cut = BRepAlgoAPI_Section(shape, plane, False)
    cut.Approximation(True)
    cut.Build()
    if not cut.IsDone():
        raise RuntimeError(f"Section failed at {station:g} mm")
    return cut.Shape()


def section_curves(section, station, deflection):
    curves = []
    for edge in items(section, TopAbs_EDGE):
        curve = BRepAdaptor_Curve(as_edge(edge))
        points = GCPnts_QuasiUniformDeflection(curve, deflection)
        if not points.IsDone() or points.NbPoints() < 2:
            raise RuntimeError(f"Unable to sample a section edge at {station:g} mm")
        line_properties = GProp_GProps()
        BRepGProp.LinearProperties_s(edge, line_properties)
        sampled = [list(points.Value(i).Coord()) for i in range(1, points.NbPoints() + 1)]
        curve_type = curve.GetType()
        record = {
            "type": curve_type.name,
            "length_mm": line_properties.Mass(),
            "chord_mm": math.dist(sampled[0], sampled[-1]),
            "points_mm": sampled,
        }
        if curve_type == GeomAbs_Circle:
            record["radius_mm"] = curve.Circle().Radius()
        curves.append(record)
    return curves


def section_direction(axis, direction):
    if axis is not None and direction is not None:
        raise ValueError("Choose one section axis or direction.")
    if axis is not None:
        index = "XYZ".index(axis)
        return tuple(float(i == index) for i in range(3))
    if direction is None:
        raise ValueError("Provide a section axis or direction.")
    vector = tuple(direction)
    if len(vector) != 3 or not all(math.isfinite(value) for value in vector):
        raise ValueError("Section direction must contain three finite components.")
    scale = max(map(abs, vector))
    if scale == 0:
        raise ValueError("Section direction must be nonzero.")
    normalized = tuple(value / scale for value in vector)
    length = math.hypot(*normalized)
    return tuple(value / length for value in normalized)


def take_section(shape, solids, direction, station, box, deflection, source_faces=None):
    center = [(lo + hi) / 2 for lo, hi in zip(box[:3], box[3:])]
    offset = station - math.fsum(point * normal for point, normal in zip(center, direction))
    anchor = [point + offset * normal for point, normal in zip(center, direction)]
    plane = gp_Pln(gp_Pnt(*anchor), gp_Dir(*direction))
    section = intersection(shape, plane, station)
    half_span = 2 * math.dist(box[:3], box[3:]) + 1
    result = {
        "station_mm": station,
        "bounding_box_mm": bounds(section),
        "curves": section_curves(section, station, deflection),
        "solid_material_sections": material_sections(solids, plane, half_span),
    }
    if source_faces is not None:
        hits = []
        for index, source in enumerate(source_faces, start=1):
            curves = section_curves(intersection(source, plane, station), station, deflection)
            if curves:
                hits.append({"source_face": index, "curves": curves})
        result["per_face_sections"] = hits
    return result


def read_step(path):
    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone:
        raise ValueError(f"Unable to read STEP file {path}")
    reader.SetSystemLengthUnit(1.0)  # Millimetres per model unit on transfer.
    if reader.TransferRoots() < 1:
        raise ValueError("STEP has no transferable shape roots")
    return reader.OneShape()


def measure(path, axis=None, fractions=(), deflection=0.01, stations_mm=(), per_face=False, *,
            direction=None, geometry_identity=False):
    with path.open("rb") as stream:
        file_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    shape = read_step(path)
    box = bounds(shape)
    if box is None:
        raise ValueError("The transferred STEP geometry is empty")
    solids = items(shape, TopAbs_SOLID)
    shells = items(shape, TopAbs_SHELL)
    faces = items(shape, TopAbs_FACE)
    vertices = [BRep_Tool.Pnt_s(as_vertex(v)).Coord() for v in items(shape, TopAbs_VERTEX)]
    vertex_box = ([min(c) for c in zip(*vertices)] + [max(c) for c in zip(*vertices)]
                  if vertices else None)
    volumes = []
    for solid in solids:
        properties = GProp_GProps()
        BRepGProp.VolumeProperties_s(solid, properties, 1e-8)
        volumes.append(properties.Mass())
    result = {
        "input_name": path.name, "sha256": file_hash, "length_unit": "mm",
        "axis": axis, "bounding_box_mm": box, "vertex_bounding_box_mm": vertex_box,
        "solid_count": len(solids), "shell_count_including_solid_boundaries": len(shells),
        "closed_shells": sum(s.Closed() for s in shells),
        "face_count": len(faces), "solid_volumes_mm3": volumes,
        "section_curve_deflection_mm": deflection, "sections": [],
    }
    if geometry_identity:
        skin = GProp_GProps()
        BRepGProp.SurfaceProperties_s(shape, skin, 1e-8)
        area = skin.Mass()
        if not math.isfinite(area) or area <= 0 or any(not math.isfinite(v) or v <= 0 for v in volumes):
            raise ValueError("Geometry identity needs finite boundary area and positive closed solid volumes")
        identity = {"schema_version": 1, "cad_sha256": file_hash, "surface_area_mm2": area,
                    "solid_volume_mm3": math.fsum(volumes)}
        moments = skin.PrincipalProperties().Moments()
        if all(math.isfinite(value) and value >= 0 for value in moments):
            identity["surface_gyration_mm2"] = sorted(value / area for value in moments)
        result["geometry_identity"] = identity
    if axis is not None or direction is not None:
        normal = section_direction(axis, direction)
        if axis is None:
            # Use the actual rotated shape bounds for projected stations.
            transform = gp_Trsf()
            transform.SetTransformation(gp_Ax3(gp_Pnt(0, 0, 0), gp_Dir(*normal)))
            local_bounds = bounds(BRepBuilderAPI_Transform(shape, transform, False).Shape())
            low, high = local_bounds[2], local_bounds[5]
            result.update(section_direction=normal, station_range_mm=[low, high])
        else:
            i = "XYZ".index(axis)
            low, high = box[i], box[i + 3]
        sources = faces if per_face else None
        for fraction in fractions:
            station = low + fraction * (high - low)
            section = take_section(shape, solids, normal, station, box, deflection, sources)
            result["sections"].append({"fraction": fraction, **section})
        for station in stations_mm:
            result["sections"].append(take_section(shape, solids, normal, station, box, deflection, sources))
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != file_hash:
            raise ValueError("STEP file changed during geometry readback")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", type=Path)
    parser.add_argument("output", type=Path)
    frame = parser.add_mutually_exclusive_group()
    frame.add_argument("--axis", type=str.upper, choices=list("XYZ"))
    frame.add_argument("--direction", nargs=3, type=float, metavar=("DX", "DY", "DZ"),
                       help="Section normal in the transferred model frame")
    locations = parser.add_mutually_exclusive_group()
    locations.add_argument("--fractions", nargs="+", type=float)
    locations.add_argument("--stations-mm", nargs="+", type=float,
                           help="Absolute section plane coordinates in the transferred model")
    parser.add_argument("--deflection-mm", type=float, default=0.01,
                        help="Maximum requested chord deflection for exported section polylines")
    parser.add_argument("--per-face", action="store_true",
                        help="Also intersect each trimmed face separately and preserve its index")
    parser.add_argument("--geometry-identity", action="store_true",
                        help="Record rigid-motion invariant measurements for cross-part regression")
    args = parser.parse_args()
    if (args.fractions or args.stations_mm or args.per_face) and args.axis is None and args.direction is None:
        parser.error("Section locations require --axis or --direction")
    if args.direction is not None:
        try:
            section_direction(None, args.direction)
        except ValueError as exc:
            parser.error(str(exc))
    fractions = args.fractions or ([] if args.stations_mm else [0.25, 0.5, 0.75])
    if not all(math.isfinite(f) and 0 < f < 1 for f in fractions):
        parser.error("Fractions must be interior to (0, 1)")
    if not math.isfinite(args.deflection_mm) or args.deflection_mm <= 0:
        parser.error("Curve deflection must be positive")
    if args.stations_mm and not all(math.isfinite(v) for v in args.stations_mm):
        parser.error("Section coordinates must be finite")
    data = measure(args.step, args.axis, fractions, args.deflection_mm, args.stations_mm or [], args.per_face,
                   direction=args.direction, geometry_identity=args.geometry_identity)
    with args.output.open("x", encoding="utf-8") as target:
        json.dump(data, target, ensure_ascii=False, allow_nan=False, indent=2)
        target.write("\n")


if __name__ == "__main__":
    main()
