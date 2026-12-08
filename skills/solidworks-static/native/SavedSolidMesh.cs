using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static int PositiveMeshIndex(double value) {
        Require(Finite(value) && value >= 1 && value <= int.MaxValue && value == Math.Truncate(value),
            "Invalid mesh ID.");
        return (int)value;
    }

    static double[] ReadTet10NodeTable(ICWMesh mesh) {
        var coordinates = Numbers(mesh.GetNodes());
        Require(mesh.NodeCount > 0 && coordinates.Length == 4 * mesh.NodeCount && coordinates.All(Finite),
            "Unexpected native node table.");
        return coordinates;
    }

    static void ExportTet10Tables(ICWMesh mesh, double[] coordinates, string nodePath, string elementPath) {
        const int nodeWidth = 4;
        using (var file = new StreamWriter(nodePath,false,new UTF8Encoding(false))) {
            file.WriteLine("id,x_mm,y_mm,z_mm");
            for (int i=0;i<coordinates.Length;i+=nodeWidth) {
                file.Write(PositiveMeshIndex(coordinates[i]));
                for (int a=1;a<nodeWidth;a++) {
                    file.Write(',');
                    file.Write((1000*coordinates[i+a]).ToString("R",CultureInfo.InvariantCulture));
                }
                file.WriteLine();
            }
        }
        var elements = Numbers(mesh.GetElements());
        const int elementWidth = 16;
        Require(elements.Length == elementWidth*mesh.ElementCount && mesh.ElementCount > 0,
            "Unexpected native solid element table length.");
        using (var file = new StreamWriter(elementPath,false,new UTF8Encoding(false))) {
            file.WriteLine("id,n1,n2,n3,n4,n5,n6,n7,n8,n9,n10");
            for (int i=0;i<elements.Length;i+=elementWidth) {
                file.Write(PositiveMeshIndex(elements[i]));
                for (int a=1;a<=10;a++) {
                    file.Write(',');
                    file.Write(PositiveMeshIndex(elements[i+a]));
                }
                file.WriteLine();
            }
        }
    }

    static string ExportTet10NodalField(string path, string header, Dictionary<int, double[]> positions,
                                        double[] data, int stride, params int[] components) {
        Require(data.Length == stride * positions.Count && data.All(Finite), "Incomplete whole-mesh field: " + header);
        var seen = new HashSet<int>();
        using (var file = new StreamWriter(path, false, new UTF8Encoding(false))) {
            file.WriteLine(header);
            for (int offset = 0; offset < data.Length; offset += stride) {
                int id = PositiveMeshIndex(data[offset]);
                Require(positions.ContainsKey(id) && seen.Add(id), "Unknown or duplicate node in field: " + header);
                file.Write(id.ToString(CultureInfo.InvariantCulture));
                foreach (int component in components) {
                    file.Write(',');
                    file.Write(data[offset + component].ToString("R", CultureInfo.InvariantCulture));
                }
                file.WriteLine();
            }
        }
        return Hash(path);
    }

    static object ExportTet10NodalFields(ICWStudy study, string directory,
                                          Dictionary<int, double[]> positions, double[] reactions) {
        var displacements = ReadSolidNodalDisplacementData(study);
        var displacementsHash = ExportTet10NodalField(Path.Combine(directory, "native-displacements.csv"),
            "id,ux_mm,uy_mm,uz_mm", positions, displacements, 5, 1, 2, 3);
        var reactionsHash = ExportTet10NodalField(Path.Combine(directory, "native-reactions.csv"),
            "id,fx_N,fy_N,fz_N,mx_N_m,my_N_m,mz_N_m", positions, reactions, 9, 1, 2, 3, 5, 6, 7);
        return new { displacements_sha256 = displacementsHash, reactions_sha256 = reactionsHash };
    }

    static double[] PlaneNormal(IFace2 face) {
        Require(face != null && face.IGetSurface().IsPlane(),"Mesh export requires planar face selections.");
        var normal = Numbers(face.Normal);
        Require(normal.Length == 3 && Math.Abs(Norm(normal)-1) < 1e-8,"Invalid planar face normal.");
        return normal;
    }

    static object ReadSolidGravity(IModelDoc2 doc, ICWLoadsAndRestraints item, CWMaterial material) {
        var gravity = (ICWGravity)item;
        int referenceType;
        var reference = item.GetReferenceGeometry(out referenceType);
        Require(reference != null && sw.IsSame(reference, GlobalXY(doc)) == 1 && gravity.Unit == 0,
            "Expected gravity in the global XY basis and SI units.");
        Require(SavedBoundarySelections(item, reference).Length == 0, "Mesh export requires whole-solid gravity.");
        var acceleration = SavedGravityAcceleration(gravity);
        Require(Finite(Norm(acceleration)) && Norm(acceleration) > 0, "Expected finite nonzero gravity.");
        bool curve;
        double density = material.GetPropertyByName2(0, "DENS", out curve);
        Require(!curve && Finite(density) && density > 0, "Expected constant positive gravity density.");
        var densityForce = acceleration.Select(value => 1e-9 * density * value).ToArray();
        Require(densityForce.All(Finite), "Invalid body-force density.");
        return new { kind = "body_force", name = item.Name, state_raw = item.State, density_kg_m3 = density,
            acceleration_m_s2 = acceleration, density_force_N_mm3 = densityForce };
    }

    sealed class SavedAffineFaceForce {
        public IFace2 face;
        public double[] force_N;
        public object weight;
    }

    static SavedAffineFaceForce ReadSavedAffineFaceForce(IModelDoc2 doc, ICWLoadsAndRestraints item, IFeature basis) {
        var force = (ICWForce)item;
        // A legacy directional load can expose default parameters until its saved property set is read.
        force.ForceBeginEdit();
        try {
            if (!force.IncludeNonUniformDistribution2) return null;
            int selectionType;
            var reference = item.GetReferenceGeometry(out selectionType);
            Require(force.ForceType == (int)swsForceType_e.swsForceTypeForceOrMoment &&
                reference != null && sw.IsSame(reference, basis) == 1,
                "Expected a nonuniform directional force in the global XY plane basis on " + item.Name);
            bool fx, fy, fz, mx, my, mz;
            double x, y, z, rx, ry, rz;
            force.GetForceComponentValues2(out fx, out fy, out fz, out x, out y, out z);
            force.GetMomentComponentValues2(out mx, out my, out mz, out rx, out ry, out rz);
            Require(!mx && !my && !mz, "Expected a force without applied moments on " + item.Name);
            var unit = (swsForceUnit_e)force.Unit;
            Require(unit == swsForceUnit_e.swsForceUnitNOrNm || unit == swsForceUnit_e.swsForceUnitlbOrlbin,
                "Unsupported units of nonuniform force on " + item.Name);
            double forceScale = unit == swsForceUnit_e.swsForceUnitNOrNm ? 1.0 : 4.4482216152605;
            var result = new[] {fx ? x : 0, fy ? y : 0, fz ? z : 0}.Select(value => value * forceScale).ToArray();
            Require(result.All(Finite) && Finite(Norm(result)) && Norm(result) > 0, "Invalid total force on " + item.Name);

            int coordinateType = force.EquationCoordinateSystemType;
            // Legacy x/y coefficient data can have an unset equation-coordinate type (0).
            Require((coordinateType == 0 || coordinateType == (int)swsCoordinateType_e.swsCoordinateTypeCartesian) &&
                string.IsNullOrWhiteSpace(force.Equation),
                "Expected the legacy Cartesian coefficient representation on " + item.Name);
            var frame = force.GetCoordinateSystem() as IFeature;
            Require(frame != null && frame.GetTypeName2() == "CoordSys", "Saved force needs a CAD coordinate system.");
            // The same equation frame can occupy a separate native selection slot.
            var selected = SavedBoundarySelections(item, reference);
            var faces = selected.OfType<IFace2>().ToArray();
            Require(faces.Length == 1 && selected.All(entity => entity is IFace2 ||
                sw.IsSame(entity, reference) == 1 || sw.IsSame(entity, frame) == 1),
                "Expected one force face and only its two reference geometries on " + item.Name);
            var face = faces[0];
            PlaneNormal(face);
            var matrix = doc.Extension.GetCoordinateSystemTransformByName(frame.Name);
            var transform = matrix == null ? null : Numbers(matrix.ArrayData);
            Require(transform != null && transform.Length >= 13 && transform.All(Finite) && Math.Abs(transform[12]-1) < 1e-9,
                "Missing or scaled force equation coordinate system.");
            double c, cx, cy, cxy, cx2, cy2;
            force.GetNonUniformData(out c, out cx, out cy, out cxy, out cx2, out cy2);
            Require(new[] {c, cx, cy}.All(Finite) && cxy == 0 && cx2 == 0 && cy2 == 0,
                "Expected an affine force weighting on " + item.Name);

            var coordinateUnit = (swsLinearUnit_e)force.EquationLinearUnit;
            double coordinateMm;
            switch (coordinateUnit) {
                case swsLinearUnit_e.swsLinearUnitMillimeters: coordinateMm = 1; break;
                case swsLinearUnit_e.swsLinearUnitCentimeters: coordinateMm = 10; break;
                case swsLinearUnit_e.swsLinearUnitMeters: coordinateMm = 1000; break;
                case swsLinearUnit_e.swsLinearUnitInches: coordinateMm = 25.4; break;
                case swsLinearUnit_e.swsLinearUnitFeet: coordinateMm = 304.8; break;
                default: throw new InvalidDataException("Unsupported force equation linear unit on " + item.Name);
            }
            return new SavedAffineFaceForce { face=face, force_N=result, weight=new {
                coordinate_system=frame.Name, coordinate_type_raw=coordinateType, coordinate_unit=coordinateUnit.ToString(),
                millimetres_per_coordinate_unit=coordinateMm,
                origin_global_mm=transform.Skip(9).Take(3).Select(value => 1000*value).ToArray(),
                x_axis_global=transform.Take(3).ToArray(),
                y_axis_global=transform.Skip(3).Take(3).ToArray(),
                coefficients_constant_x_y=new[] {c, cx, cy}
            }};
        } finally {
            Check(force.ForceEndEdit(), "Close saved force readback");
        }
    }

    static object[] SolidMeshBoundaries(IModelDoc2 doc, ICWStudy study, CWMaterial material, HashSet<int> supportNodes) {
        var manager = study.LoadsAndRestraintsManager;
        var boundaries = new List<object>();
        IFeature basis = null;
        for (int i=0;i<manager.Count;i++) {
            int error;
            var item = manager.GetLoadsAndRestraints(i,out error);
            Check(error,"Read solid mesh boundary");
            Require(item.State == 0, "Expected an active boundary on " + item.Name);
            if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeGravity) {
                boundaries.Add(ReadSolidGravity(doc, item, material));
                continue;
            }
            Require(item.EntityCount > 0,"Empty boundary selection.");
            if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce) {
                var force = (ICWForce)item;
                if (force.ForceType == (int)swsForceType_e.swsForceTypeForceOrMoment || force.IncludeNonUniformDistribution2) {
                    if (basis == null) basis = GlobalXY(doc);
                    var affine = ReadSavedAffineFaceForce(doc, item, basis);
                    if (affine != null) {
                        var affineArea = 1e6*affine.face.GetArea();
                        Require(Finite(affineArea) && affineArea > 0, "Invalid loaded face area on " + item.Name);
                        boundaries.Add(new { kind="nonuniform_face_force", native_kind="directional total force on a plane",
                            name=item.Name, state_raw=item.State, nodes=Nodes(study.Mesh,affine.face).Keys.OrderBy(id=>id).ToArray(),
                            area_mm2=affineArea, applied_force_N=affine.force_N, weight=affine.weight });
                        continue;
                    }
                }
                var observed = ReadUniformFaceForce(item, basis);
                PlaneNormal(observed.face);
                double area = 1e6 * observed.face.GetArea();
                Require(Finite(area) && area > 0, "Invalid loaded face area on " + item.Name);
                var nodeIds = Nodes(study.Mesh, observed.face).Keys.OrderBy(id => id).ToArray();
                var nativeKind = observed.components_enabled == null ? "uniform normal total force" : "uniform total force on a plane";
                boundaries.Add(new { kind="pressure", native_kind=nativeKind, name=item.Name,
                    state_raw=item.State, nodes=nodeIds, area_mm2=area, applied_force_N=observed.force_N,
                    traction_MPa=observed.force_N.Select(value => value / area).ToArray() });
                continue;
            }
            SavedPressure pressure = null;
            if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypePressure) {
                pressure = ReadSavedPressure(doc, (ICWPressure)item);
                Require(pressure.pressure_type_code == (int)swsPressureType_e.swsPressureTypeNormal && !pressure.nonuniform,
                    "Expected uniform normal pressure.");
                // The solver can retain an inward traction with the saved reverse flag set.
                // The definition alone cannot identify the applied side in that case.
                Require(!pressure.reverse_direction,
                    "Reversed normal pressure needs independent applied-traction evidence before mesh export.");
                Require(pressure.unit_code == (int)swsStrengthUnit_e.swsStrengthUnitPascal ||
                    pressure.unit_code == (int)swsStrengthUnit_e.swsStrengthUnitNewtonPerSquareMillimeter,"Unsupported pressure units.");
                Require(Finite(pressure.value) && pressure.value > 0,"Expected a positive pressure magnitude.");
            }
            foreach (var entity in SavedBoundarySelections(item, null)) {
                var face = entity as IFace2;
                var normal = PlaneNormal(face);
                var nodeIds = Nodes(study.Mesh,face).Keys.OrderBy(id=>id).ToArray();
                if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint) {
                    var restraint = (ICWRestraint)item;
                    int[] components;
                    if (restraint.RestraintType == (int)swsRestraintType_e.swsRestraintTypeFixed) {
                        components = new[]{0,1,2};
                    } else {
                        Require(restraint.RestraintType == (int)swsRestraintType_e.swsRestraintTypeRoller,
                            "Mesh export supports fixed and axis-aligned roller restraints.");
                        components = Enumerable.Range(0,3).Where(axis=>Math.Abs(normal[axis]) > 1-1e-8).ToArray();
                        Require(components.Length == 1 && normal.Where((n,axis)=>axis != components[0]).All(n=>Math.Abs(n)<1e-8),
                            "Roller face normal is not aligned with a global axis.");
                    }
                    supportNodes.UnionWith(nodeIds);
                    boundaries.Add(new { kind="restraint", name=item.Name, state_raw=item.State, nodes=nodeIds, components });
                } else {
                    Require(pressure != null,
                        "Mesh export supports uniform normal pressure, planar force and whole-solid gravity.");
                    double mpa = pressure.unit_code == (int)swsStrengthUnit_e.swsStrengthUnitPascal ? pressure.value/1e6 : pressure.value;
                    var traction = normal.Select(n=>-n*mpa).ToArray();
                    boundaries.Add(new { kind="pressure", name=item.Name, state_raw=item.State, nodes=nodeIds,
                        area_mm2=1e6*face.GetArea(), traction_MPa=traction });
                }
            }
        }
        return boundaries.ToArray();
    }

    static void ExportSavedSolidMesh(string requestPath,string directory) {
        var frozen = Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request = ReadObject(frozen);
        Keys(request,"model model_sha256 cwr cwr_sha256","configuration study export_nodal_fields");
        bool exportFields = SolidFieldsFlag(request, "export_nodal_fields");
        string model=TextField(request,"model"), cwr=TextField(request,"cwr");
        string modelHash=TextField(request,"model_sha256"), cwrHash=TextField(request,"cwr_sha256");
        Require(Path.IsPathRooted(model) && string.Equals(Path.GetExtension(model),".sldprt",StringComparison.OrdinalIgnoreCase) &&
            Path.IsPathRooted(cwr) && string.Equals(Path.GetExtension(cwr),".cwr",StringComparison.OrdinalIgnoreCase),
            "Expected absolute SLDPRT and CWR paths.");
        Require(SameDigest(Hash(model),modelHash) && SameDigest(Hash(cwr),cwrHash),"Approved static artifact fingerprint differs.");
        string name = request.ContainsKey("study") ? TextField(request,"study") : null;
        string configuration = request.ContainsKey("configuration") ? TextField(request,"configuration") : null;
        string nodePath=Path.Combine(directory,"nodes.csv"), elementPath=Path.Combine(directory,"tet10.csv");
        bool owned;
        object manifest;
        var doc = OpenPart(model,true,out owned);
        try {
            var study = SelectSavedStudy(doc,name,configuration);
            var opts = study.StaticStudyOptions;
            string folder = Path.GetFullPath(opts.ResultFolder).TrimEnd('\\');
            Require(string.Equals(folder,Path.GetDirectoryName(cwr),StringComparison.OrdinalIgnoreCase) &&
                string.Equals(Path.GetFileNameWithoutExtension(cwr),Path.GetFileNameWithoutExtension(model)+"-"+study.Name,StringComparison.OrdinalIgnoreCase),
                "Static study does not point to the approved CWR.");
            Require(!opts.LargeDisplacement2 && !opts.UseInPlaneEffect2 && !opts.UseSoftSpring2 && !opts.UseInertialRelief2 &&
                !opts.CheckFlowPressure2 && opts.ThermalResults == 0,"Expected small-displacement static options.");
            var bodies = Bodies(doc);
            Require(bodies.Length == 1 && study.ContactManager.ContactSetCount == 0 && study.ContactManager.ContactComponentCount == 0,
                "Expected one continuous solid without contact definitions.");
            var mesh = study.Mesh;
            Require(mesh.Quality == (int)swsMeshQuality_e.swsMeshQualityHigh && !mesh.IsMeshFailed2 && study.Results != null,
                "Expected solved quadratic static solid mesh.");
            int code;
            var component = study.SolidManager.GetComponentAt(0,out code);
            Check(code,"Read simulation component");
            Require(component.SolidBodyCount == 1,"Expected one simulation body.");
            var body = component.GetSolidBodyAt(0,out code);
            Check(code,"Read simulation body");
            var m = body.GetSolidBodyMaterial();
            Require(m != null && m.ModelType == 0,"Expected linear isotropic elasticity.");
            bool curve;
            double young = m.GetPropertyByName2(0,"EX",out curve)/1e6;
            Require(!curve && Finite(young) && young > 0,"Expected constant positive Young's modulus.");
            double poisson = m.GetPropertyByName2(0,"NUXY",out curve);
            Require(!curve && poisson > -1 && poisson < 0.5,"Expected constant valid Poisson ratio.");
            var supportNodes = new HashSet<int>();
            var boundaries = SolidMeshBoundaries(doc, study, m, supportNodes);
            Require(supportNodes.Count > 0, "Expected restrained nodes for the native reaction audit.");
            var nativeU = study.Results.GetMinMaxDisplacement((int)swsDisplacementComponent_e.swsDisplacementComponentURES,
                1,null,(int)swsLinearUnit_e.swsLinearUnitMillimeters,out code);
            var peak = Maximum(mesh,nativeU,code);
            var coordinates = ReadTet10NodeTable(mesh);
            var positions = new Dictionary<int, double[]>();
            for (int i = 0; i < coordinates.Length; i += 4)
                positions.Add(PositiveMeshIndex(coordinates[i]), new[] {coordinates[i + 1], coordinates[i + 2], coordinates[i + 3]});
            var reactionData = ReadSolidNodalReactionData(study);
            var wrench = SumSolidNodalWrench(reactionData, positions, supportNodes, false);
            ExportTet10Tables(mesh, coordinates, nodePath, elementPath);
            var nodalFields = exportFields ? ExportTet10NodalFields(study, directory, positions, reactionData) : null;
            manifest = new { schema="solid-static-tet10/1", model, model_sha256=modelHash, cwr, cwr_sha256=cwrHash,
                study=study.Name, configuration=study.ConfigurationName, step=1, node_count=mesh.NodeCount, element_count=mesh.ElementCount,
                volume_mm3=1e9*Numbers(bodies[0].GetMassProperties(1))[3], young_MPa=young, poisson,
                boundaries, native_ures_max_mm=peak.value, native_peak_node=peak.node,
                native_reaction_force_N=wrench.force_N, native_reaction_moment_about_origin_N_m=wrench.moment_about_global_origin_Nm,
                nodes_sha256=Hash(nodePath), tet10_sha256=Hash(elementPath), native_nodal_fields=nodalFields };
        } finally {
            if (owned) sw.CloseDoc(doc.GetTitle());
        }
        Require(SameDigest(Hash(model),modelHash) && SameDigest(Hash(cwr),cwrHash),"Read-only export changed a static artifact.");
        string output = Path.Combine(directory,"mesh.json");
        Write(output,manifest);
        Console.WriteLine(Json.Serialize(new { mesh=output, sha256=Hash(output) }));
    }
}
