using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    const int MeshMetres = (int)swsLinearUnit_e.swsLinearUnitMeters;

    static partial void RunSolidFaceAction(string action, string path, string dir, ref bool handled) {
        switch (action) {
            case "prepare-face-force":
                PrepareFaceForce(path, dir);
                handled = true;
                return;
            case "read-solid-fields":
                ReadSolidFields(path, dir);
                handled = true;
                return;
        }
    }

    sealed class FaceForceTarget {
        public string surface;
        public double area_mm2, radius_mm;
        public bool concave;
        public double[] centroid_mm, outward_normal, axis_direction, axis_point_mm;
    }

    sealed class FaceForceTolerances {
        public double centroid_mm, area_mm2, radius_mm, axis_offset_mm, direction;
    }

    static FaceForceTarget ReadFaceForceTarget(object raw, string field, bool typed) {
        var data = ObjectAt(raw, field);
        string surface = typed ? TextField(data, "surface") : "plane";
        Require(surface == "plane" || surface == "cylinder", field + ": expected a plane or cylinder.");
        string common = (typed ? "surface " : "") + "area_mm2 centroid_mm ";
        Keys(data, common + (surface == "plane" ? "outward_normal" : "axis_direction axis_point_mm radius_mm concave"));
        var area = Number(data["area_mm2"], field + ".area_mm2");
        Require(area > 0, field + ": expected positive area.");
        var target = new FaceForceTarget { surface = surface, area_mm2 = area,
            centroid_mm = FaceForceVector(data["centroid_mm"], field + ".centroid_mm") };
        if (surface == "plane") {
            target.outward_normal = FaceForceDirection(data["outward_normal"], field + ".outward_normal");
        } else {
            target.axis_direction = FaceForceDirection(data["axis_direction"], field + ".axis_direction");
            target.axis_point_mm = FaceForceVector(data["axis_point_mm"], field + ".axis_point_mm");
            target.radius_mm = Number(data["radius_mm"], field + ".radius_mm");
            Require(target.radius_mm > 0 && data["concave"] is bool, field + ": expected positive radius and a concavity flag.");
            target.concave = (bool)data["concave"];
        }
        return target;
    }

    static double[] FaceForceVector(object raw, string field) {
        NumberArray(raw, field, 3);
        return ((IList)raw).Cast<object>().Select(value => Number(value, field)).ToArray();
    }

    static double[] FaceForceDirection(object raw, string field) {
        var vector = FaceForceVector(raw, field);
        double length = Norm(vector);
        Require(Math.Abs(length - 1) < 1e-5, field + ": expected a unit direction.");
        return vector.Select(v => v / length).ToArray();
    }

    static double FaceForceTolerance(Dictionary<string,object> request, string field, double fallback) {
        double result = request.ContainsKey(field) ? Number(request[field], field) : fallback;
        Require(result > 0, field + ": expected a positive tolerance.");
        return result;
    }

    static double VectorDifference(double[] a, double[] b) { return Norm(a.Zip(b, (x, y) => x - y).ToArray()); }

    static double FaceForceDot(double[] a, double[] b) { return a.Zip(b, (x, y) => x * y).Sum(); }

    static double[] FaceForceRadialOffset(double[] point, double[] origin, double[] axis) {
        var delta = point.Zip(origin, (p, o) => p - o).ToArray();
        double axial = FaceForceDot(delta, axis);
        return delta.Zip(axis, (d, a) => d - axial * a).ToArray();
    }

    static double[] TrimmedFaceCentroid(IFace2 face, bool planar) {
        var sheet = (IBody2)face.CreateSheetBody();
        Require(sheet != null, "Could not create a temporary sheet of the trimmed face.");
        var props = Numbers(sheet.GetMassProperties(1));
        // The face and sheet area integrators can differ slightly on curved trim boundaries.
        double area = face.GetArea();
        double relativeTolerance = planar ? 1e-7 : 1e-5;
        Require(props.Length >= 4 && props.Take(4).All(Finite)
                && Math.Abs(props[3] - area) <= 1e-12 + relativeTolerance * area,
                "Temporary sheet mass properties do not describe the selected face: " +
                Json.Serialize(new { face_area_m2 = area, sheet_properties = props }));
        return props.Take(3).Select(v => v * 1000).ToArray();
    }

    static object MatchCylinder(IModelDoc2 doc, IFace2 face, ISurface surface, FaceForceTarget target,
                                FaceForceTolerances tolerance, double area) {
        var values = Numbers(surface.CylinderParams);
        Require(values.Length == 7 && values.All(Finite), "Invalid native cylinder parameters.");
        var axisPoint = values.Take(3).Select(x => x * 1000).ToArray();
        var rawAxis = values.Skip(3).Take(3).ToArray();
        double axisLength = Norm(rawAxis);
        Require(Math.Abs(axisLength - 1) < 1e-5, "Invalid native cylinder axis.");
        var axis = rawAxis.Select(x => x / axisLength).ToArray();
        double radius = values[6] * 1000;
        var alignedAxis = FaceForceDot(axis, target.axis_direction) < 0 ? axis.Select(x => -x).ToArray() : axis;
        if (Math.Abs(radius - target.radius_mm) > tolerance.radius_mm ||
            VectorDifference(alignedAxis, target.axis_direction) > tolerance.direction ||
            Norm(FaceForceRadialOffset(target.axis_point_mm, axisPoint, axis)) > tolerance.axis_offset_mm) return null;
        var centroid = TrimmedFaceCentroid(face, false);
        if (VectorDifference(centroid, target.centroid_mm) > tolerance.centroid_mm) return null;

        var point = Numbers(face.GetClosestPointOn(centroid[0] / 1000, centroid[1] / 1000, centroid[2] / 1000));
        Require(point.Length == 5 && point.All(Finite), "Cannot locate a sample on the trimmed cylinder.");
        var evaluated = Numbers(surface.Evaluate(point[3], point[4], 0, 0));
        Require(evaluated.Length == 6 && evaluated.All(Finite), "Cannot read a cylinder face normal.");
        var sample = evaluated.Take(3).Select(x => x * 1000).ToArray();
        var sense = face.FaceInSurfaceSense() ? -1 : 1;
        var normal = evaluated.Skip(3).Select(x => x * sense).ToArray();
        var radial = FaceForceRadialOffset(sample, axisPoint, axis);
        double alignment = FaceForceDot(normal, radial) / Norm(radial);
        Require(Math.Abs(Math.Abs(alignment) - 1) < 1e-6, "Cylinder normal is not radial at the sample.");
        bool concave = alignment < 0;
        if (concave != target.concave) return null;
        return new { surface = "cylinder", area_mm2 = area, centroid_mm = centroid, radius_mm = radius,
            axis_direction = axis, axis_point_mm = axisPoint, concave, sample_mm = sample, sample_outward_normal = normal,
            persist_ref = Convert.ToBase64String((byte[])doc.Extension.GetPersistReference3(face)),
            centroid_method = "mass properties of a temporary sheet of the trimmed face" };
    }

    static Tuple<IFace2, object> BindFaceForceTarget(IModelDoc2 doc, IFace2[] faces, FaceForceTarget target,
                                                      FaceForceTolerances tolerance, string role) {
        var matches = new List<Tuple<IFace2, object>>();
        foreach (var face in faces) {
            var surface = face.IGetSurface();
            var area = face.GetArea() * 1e6;
            if (Math.Abs(area - target.area_mm2) > tolerance.area_mm2) continue;
            if (target.surface == "plane" && surface.IsPlane()) {
                var normal = Numbers(face.Normal);
                if (VectorDifference(normal, target.outward_normal) > tolerance.direction) continue;
                var center = TrimmedFaceCentroid(face, true);
                if (VectorDifference(center, target.centroid_mm) > tolerance.centroid_mm) continue;
                var evidence = new { surface = "plane", area_mm2 = area, centroid_mm = center, outward_normal = normal,
                    persist_ref = Convert.ToBase64String((byte[])doc.Extension.GetPersistReference3(face)),
                    centroid_method = "mass properties of a temporary sheet of the trimmed face" };
                matches.Add(Tuple.Create(face, (object)evidence));
            } else if (target.surface == "cylinder" && surface.IsCylinder()) {
                var evidence = MatchCylinder(doc, face, surface, target, tolerance, area);
                if (evidence != null) matches.Add(Tuple.Create(face, evidence));
            }
        }
        Require(matches.Count == 1, role + " matched " + matches.Count + " native " + target.surface +
            " faces by geometry. Check source tolerances and the imported face partitions.");
        return matches[0];
    }

    static void ApplyFaceForceMaterial(ICWStudy study, MaterialInput input) {
        int code;
        var component = study.SolidManager.GetComponentAt(0, out code);
        Check(code, "Read study component");
        Require(study.SolidManager.ComponentCount == 1 && component.SolidBodyCount == 1, "Expected one simulation solid body.");
        var body = component.GetSolidBodyAt(0, out code);
        Check(code, "Read study body");
        var material = body.GetDefaultMaterial();
        material.MaterialUnits = (int)swsUnit_e.swsUnitSI;
        material.ModelType = (int)swsMaterialModelType_e.swsMaterialModelTypeLinearElasticIsotropic;
        material.MaterialName = input.name;
        material.SetPropertyByName2("EX", input.young_pa, false);
        material.SetPropertyByName2("NUXY", input.poisson, false);
        material.SetPropertyByName2("GXY", input.young_pa / (2 * (1 + input.poisson)), false);
        if (input.density_kg_m3 > 0) material.SetPropertyByName2("DENS", input.density_kg_m3, false);
        Check(body.SetSolidBodyMaterial(material), "Set linear elastic material");
        var saved = body.GetSolidBodyMaterial();
        bool curve;
        Require(saved != null && saved.ModelType == material.ModelType && saved.MaterialName == input.name
                && Close(saved.GetPropertyByName2(0, "EX", out curve), input.young_pa)
                && Close(saved.GetPropertyByName2(0, "NUXY", out curve), input.poisson)
                && (input.density_kg_m3 == 0 || Close(saved.GetPropertyByName2(0, "DENS", out curve), input.density_kg_m3)),
                "Saved material differs from the input.");
    }

    static void ApplyNormalFaceForce(ICWStudy study, IFace2[] fixedFaces, IFace2 loadedFace, double[] appliedForce) {
        var normal = Numbers(loadedFace.Normal);
        // The signed normal force uses compression as positive in the native API.
        double signedMagnitude = -FaceForceDot(appliedForce, normal);
        double magnitude = Math.Abs(signedMagnitude);
        Require(Finite(magnitude) && magnitude > 0 &&
            VectorDifference(appliedForce, normal.Select(v => -signedMagnitude * v).ToArray()) <= 1e-7 * magnitude,
            "The global force vector must be normal to the selected plane.");
        var manager = study.LoadsAndRestraintsManager;
        int code, selection;
        manager.AddRestraint((int)swsRestraintType_e.swsRestraintTypeFixed, fixedFaces.Cast<object>().ToArray(), null, out code);
        Check(code, "Add fixed support");
        var force = manager.AddForce3((int)swsForceType_e.swsForceTypeNormal,
            (int)swsSelectionType_e.swsSelectionFaceEdgeVertexPoint, -1, 0, 0, 0, new double[0], new double[0],
            false, false, 0, 0, 0, magnitude, Enumerable.Repeat(1.0, 6).ToArray(), false, false,
            new object[] { loadedFace }, null, false, out code);
        Check(code, "Add uniform total face force");
        force.ForceBeginEdit();
        force.Unit = (int)swsForceUnit_e.swsForceUnitNOrNm;
        force.NormalForceOrTorqueValue = signedMagnitude;
        Check(force.ForceEndEdit(), "Set signed normal force in newtons");
        Require(manager.Count == 2, "Expected one fixture and one load.");
        var items = Enumerable.Range(0, manager.Count).Select(i => {
            int error;
            var item = manager.GetLoadsAndRestraints(i, out error);
            Check(error, "Read committed boundary " + i);
            return item;
        }).ToArray();
        var savedSupport = items.Single(item => item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint);
        var savedLoad = items.Single(item => item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce);
        var fixture = (ICWRestraint)savedSupport;
        var savedForce = (ICWForce)savedLoad;
        var direction = Numbers(savedLoad.GetDirection());
        var selected = Enumerable.Range(0, savedSupport.EntityCount).Select(i => savedSupport.GetEntityAt(i, out selection)).ToArray();
        bool supportMatches = selected.Length == fixedFaces.Length &&
            fixedFaces.All(f => selected.Count(s => sw.IsSame(s, f) == 1) == 1);
        bool loadMatches = savedLoad.EntityCount == 1 && sw.IsSame(savedLoad.GetEntityAt(0, out selection), loadedFace) == 1;
        // GetDirection exposes the normal axis. The signed value and CAD normal determine traction.
        bool directionMatches = direction.Length == 3 && direction.All(Finite) &&
            Math.Abs(Math.Abs(FaceForceDot(direction, normal)) - 1) <= 1e-7;
        Require(fixture.RestraintType == (int)swsRestraintType_e.swsRestraintTypeFixed
                && supportMatches
                && savedForce.ForceType == (int)swsForceType_e.swsForceTypeNormal
                && savedForce.Unit == (int)swsForceUnit_e.swsForceUnitNOrNm && !savedForce.IncludeNonUniformDistribution2
                && loadMatches && directionMatches && Close(savedForce.NormalForceOrTorqueValue, signedMagnitude)
                && Math.Sign(savedForce.NormalForceOrTorqueValue) == Math.Sign(signedMagnitude),
                "Native boundary readback differs: " + Json.Serialize(new { supportMatches, loadMatches, direction,
                    restraint_type = fixture.RestraintType, force_type = savedForce.ForceType, force_unit = savedForce.Unit,
                    native_force = savedForce.NormalForceOrTorqueValue, nonuniform = savedForce.IncludeNonUniformDistribution2,
                    expected_force_N = appliedForce, boundary_count = manager.Count }));
    }

    static void PrepareFaceForce(string requestFile, string dir) {
        string requestPath = Path.Combine(dir, "request.json");
        File.Copy(requestFile, requestPath);
        var request = ReadObject(requestPath);
        Keys(request, "model model_sha256 configuration study material loaded_face force_N mesh",
            "fixed_face fixed_faces centroid_tol_mm area_tol_mm2 radius_tol_mm axis_offset_tol_mm direction_tol");
        string source = TextField(request, "model");
        string sourceHash = TextField(request, "model_sha256");
        string configuration = TextField(request, "configuration");
        string studyName = TextField(request, "study");
        Require(Path.IsPathRooted(source) && string.Equals(Path.GetExtension(source), ".sldprt", StringComparison.OrdinalIgnoreCase)
                && SameDigest(Hash(source), sourceHash), "Expected a pinned absolute SLDPRT source.");
        bool legacy = request.ContainsKey("fixed_face");
        Require(legacy != request.ContainsKey("fixed_faces"), "Specify either fixed_face or fixed_faces.");
        FaceForceTarget[] fixedTargets;
        if (legacy) fixedTargets = new[] { ReadFaceForceTarget(request["fixed_face"], "fixed_face", false) };
        else {
            var entries = request["fixed_faces"] as IList;
            Require(entries != null && entries.Count > 0, "fixed_faces must contain one or more face targets.");
            fixedTargets = entries.Cast<object>().Select((value, i) =>
                ReadFaceForceTarget(value, "fixed_faces[" + i + "]", true)).ToArray();
        }
        var loadTarget = ReadFaceForceTarget(request["loaded_face"], "loaded_face", false);
        var force = FaceForceVector(request["force_N"], "force_N");
        var tolerance = new FaceForceTolerances {
            centroid_mm = FaceForceTolerance(request, "centroid_tol_mm", 0.001),
            area_mm2 = FaceForceTolerance(request, "area_tol_mm2", 0.001),
            radius_mm = FaceForceTolerance(request, "radius_tol_mm", 0.001),
            axis_offset_mm = FaceForceTolerance(request, "axis_offset_tol_mm", 0.001),
            direction = FaceForceTolerance(request, "direction_tol", 1e-6)
        };
        Require(tolerance.direction < 1, "direction_tol must distinguish normal directions.");
        var mat = ObjectAt(request["material"], "material");
        Keys(mat, "name young_pa poisson", "density_kg_m3");
        var material = new MaterialInput { name = TextField(mat, "name"), young_pa = Number(mat["young_pa"], "young_pa"),
            poisson = Number(mat["poisson"], "poisson"), density_kg_m3 = mat.ContainsKey("density_kg_m3") ?
                Number(mat["density_kg_m3"], "density_kg_m3") : 0 };
        Require(material.young_pa > 0 && material.poisson > -1 && material.poisson < 0.5 &&
                (!mat.ContainsKey("density_kg_m3") || material.density_kg_m3 > 0), "Invalid isotropic elastic material.");
        var meshInput = ObjectAt(request["mesh"], "mesh");
        Keys(meshInput, "order max_mm min_mm");
        double order = Number(meshInput["order"], "mesh.order");
        double maximum = Number(meshInput["max_mm"], "mesh.max_mm") / 1000;
        double minimum = Number(meshInput["min_mm"], "mesh.min_mm") / 1000;
        Require((order == 1 || order == 2) && minimum > 0 && maximum >= minimum, "Invalid tetrahedral order or curvature mesh sizes.");

        string model = Path.Combine(dir, "work_" + Guid.NewGuid().ToString("N").Substring(0, 12) + ".sldprt");
        File.Copy(source, model);
        File.SetAttributes(model, FileAttributes.Normal);
        Require(SameDigest(Hash(model), sourceHash), "Input changed during copying.");
        bool owned;
        var doc = OpenPart(model, false, out owned);
        object savedMesh;
        int warnings = 0;
        try {
            Require(doc.ConfigurationManager.ActiveConfiguration.Name == configuration || doc.ShowConfiguration2(configuration),
                    "The requested configuration is unavailable.");
            var bodies = Bodies(doc);
            Require(bodies.Length == 1, "Face force preparation expects one solid body.");
            var faces = Faces(bodies[0]);
            var clamps = fixedTargets.Select((target, i) =>
                BindFaceForceTarget(doc, faces, target, tolerance, "Fixed face " + (i + 1))).ToArray();
            var load = BindFaceForceTarget(doc, faces, loadTarget, tolerance, "Loaded face");
            for (int i = 0; i < clamps.Length; i++) {
                Require(sw.IsSame(clamps[i].Item1, load.Item1) != 1, "Fixed and loaded faces must be distinct.");
                Require(clamps.Take(i).All(item => sw.IsSame(item.Item1, clamps[i].Item1) != 1),
                    "Fixed face targets must match distinct native faces.");
            }
            object faceEvidence = legacy
                ? (object)new { model, configuration, fixed_face = clamps[0].Item2, loaded_face = load.Item2 }
                : new { model, configuration, fixed_faces = clamps.Select(item => item.Item2).ToArray(), loaded_face = load.Item2 };
            Write(Path.Combine(dir, "face-matches.json"), faceEvidence);
            var manager = sim.ActiveDoc.StudyManager;
            Require(!Enumerable.Range(0, manager.StudyCount).Any(i => manager.GetStudy(i).Name == studyName),
                    "A study with the requested name already exists.");
            int code;
            var study = manager.CreateNewStudy3(studyName, 0, 0, out code);
            Check(code, "Create solid static study");
            var options = study.StaticStudyOptions;
            options.ResultFolder = dir;
            options.LargeDisplacement2 = false;
            options.UseInPlaneEffect2 = false;
            options.UseInertialRelief2 = false;
            options.UseSoftSpring2 = false;
            options.CheckFlowPressure2 = false;
            options.ThermalResults = 0;
            options.AdaptiveMethodType = 0;
            options.ComputeFreeBodyForce2 = true;
            Require(study.Name == studyName && study.AnalysisType == 0 && study.MeshType == 0 &&
                    study.ConfigurationName == configuration &&
                    !options.LargeDisplacement2 && !options.UseInPlaneEffect2 && !options.UseInertialRelief2 && !options.UseSoftSpring2 &&
                    !options.CheckFlowPressure2 && options.ThermalResults == 0 && options.AdaptiveMethodType == 0,
                    "Static study option readback differs.");
            Require(string.Equals(Path.GetFullPath(options.ResultFolder).TrimEnd('\\'), dir.TrimEnd('\\'),
                    StringComparison.OrdinalIgnoreCase), "Study result directory differs from the work directory.");
            ApplyFaceForceMaterial(study, material);
            ApplyNormalFaceForce(study, clamps.Select(item => item.Item1).ToArray(), load.Item1, force);
            Write(Path.Combine(dir, "definition.json"), SavedDefinition(doc, study));

            var mesh = study.Mesh;
            int quality = order == 1 ? (int)swsMeshQuality_e.swsMeshQualityDraft : (int)swsMeshQuality_e.swsMeshQualityHigh;
            mesh.MesherType = (int)swsMesherType_e.swsMesherTypeAlternate;
            mesh.Quality = quality;
            mesh.Unit = MeshMetres;
            mesh.MinElementSize = minimum;
            mesh.MaxElementSize = maximum;
            mesh.SaveSettingsWithoutMeshing2 = false;
            // In curvature mode these arguments carry the maximum and minimum, in the selected length unit.
            code = study.CreateMesh(MeshMetres, maximum, minimum);
            Check(code, "Store curvature mesh settings");
            mesh.Unit = MeshMetres;
            Require(mesh.MesherType == (int)swsMesherType_e.swsMesherTypeAlternate && mesh.Quality == quality
                    && Close(mesh.MaxElementSize, maximum) && Close(mesh.MinElementSize, minimum)
                    && !mesh.IsMeshFailed2 && mesh.NodeCount > 0 && mesh.ElementCount > 0, "Curvature mesh readback differs.");
            savedMesh = new { order, quality, mesher = mesh.MesherType, max_mm = 1000 * mesh.MaxElementSize,
                min_mm = 1000 * mesh.MinElementSize, nodes = mesh.NodeCount, elements = mesh.ElementCount };
            code = 0;
            Require(doc.Save3(1, ref code, ref warnings) && code == 0, "Save prepared study failed: " + code);
        } finally { if (owned) sw.CloseDoc(doc.GetTitle()); }
        Require(SameDigest(Hash(source), sourceHash), "Input changed during study preparation.");
        var result = new { model, model_sha256 = Hash(model), configuration, study = studyName, mesh = savedMesh,
            input_sha256 = sourceHash, request_sha256 = Hash(requestPath), save_warnings = warnings };
        Write(Path.Combine(dir, "prepared.json"), result);
        Console.WriteLine(Json.Serialize(result));
    }
}
