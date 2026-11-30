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

    sealed class PlanarFaceTarget {
        public double area_mm2;
        public double[] centroid_mm, outward_normal;
    }

    static PlanarFaceTarget ReadPlanarFace(object raw, string field) {
        var data = ObjectAt(raw, field);
        Keys(data, "area_mm2 centroid_mm outward_normal");
        var area = Number(data["area_mm2"], field + ".area_mm2");
        var center = FaceForceVector(data["centroid_mm"], field + ".centroid_mm");
        var normal = FaceForceVector(data["outward_normal"], field + ".outward_normal");
        double length = Norm(normal);
        Require(area > 0 && Math.Abs(length - 1) < 1e-5, field + ": expected positive area and a unit outward normal.");
        return new PlanarFaceTarget { area_mm2 = area, centroid_mm = center, outward_normal = normal.Select(v => v / length).ToArray() };
    }

    static double[] FaceForceVector(object raw, string field) {
        NumberArray(raw, field, 3);
        return ((IList)raw).Cast<object>().Select(value => Number(value, field)).ToArray();
    }

    static double VectorDifference(double[] a, double[] b) { return Norm(a.Zip(b, (x, y) => x - y).ToArray()); }

    static double[] PlanarFaceCentroid(IFace2 face) {
        var sheet = (IBody2)face.CreateSheetBody();
        Require(sheet != null, "Could not create a temporary sheet of the trimmed face.");
        var props = Numbers(sheet.GetMassProperties(1));
        // For a sheet body slot 3 is area and slot 4 is perimeter.
        Require(props.Length >= 4 && props.Take(4).All(Finite)
                && Math.Abs(props[3] - face.GetArea()) <= 1e-12 + 1e-7 * face.GetArea(),
                "Temporary sheet mass properties do not describe the selected face: " +
                Json.Serialize(new { face_area_m2 = face.GetArea(), sheet_properties = props }));
        return props.Take(3).Select(v => v * 1000).ToArray();
    }

    static Tuple<IFace2, object> BindPlanarFace(IModelDoc2 doc, IFace2[] faces, PlanarFaceTarget target,
                                                double centroidTolerance, double areaTolerance, string role) {
        var matches = new List<Tuple<IFace2, object>>();
        foreach (var face in faces) {
            if (!face.IGetSurface().IsPlane()) continue;
            var area = face.GetArea() * 1e6;
            var normal = Numbers(face.Normal);
            if (Math.Abs(area - target.area_mm2) > areaTolerance || VectorDifference(normal, target.outward_normal) > 1e-6) continue;
            var center = PlanarFaceCentroid(face);
            if (VectorDifference(center, target.centroid_mm) > centroidTolerance) continue;
            var evidence = new { surface = "plane", area_mm2 = area, centroid_mm = center, outward_normal = normal,
                persist_ref = Convert.ToBase64String((byte[])doc.Extension.GetPersistReference3(face)),
                centroid_method = "mass properties of a temporary sheet of the trimmed face" };
            matches.Add(Tuple.Create(face, (object)evidence));
        }
        Require(matches.Count == 1, role + " matched " + matches.Count + " planar faces by area, centroid and outward normal.");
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

    static void ApplyNormalFaceForce(ICWStudy study, IFace2 fixedFace, IFace2 loadedFace, double[] appliedForce) {
        double magnitude = Norm(appliedForce);
        var expectedInwardForce = Numbers(loadedFace.Normal).Select(v => -magnitude * v).ToArray();
        Require(Finite(magnitude) && magnitude > 0 && VectorDifference(appliedForce, expectedInwardForce) <= 1e-7 * magnitude,
                "The global force vector must point inward normal to the selected plane.");
        var manager = study.LoadsAndRestraintsManager;
        int code, selection;
        var fixture = manager.AddRestraint((int)swsRestraintType_e.swsRestraintTypeFixed, new object[] { fixedFace }, null, out code);
        Check(code, "Add fixed support");
        var force = manager.AddForce3((int)swsForceType_e.swsForceTypeNormal,
            (int)swsSelectionType_e.swsSelectionFaceEdgeVertexPoint, -1, 0, 0, 0, new double[0], new double[0],
            false, false, 0, 0, 0, magnitude, Enumerable.Repeat(1.0, 6).ToArray(), false, false,
            new object[] { loadedFace }, null, false, out code);
        Check(code, "Add uniform total face force");
        force.ForceBeginEdit();
        force.Unit = (int)swsForceUnit_e.swsForceUnitNOrNm;
        force.NormalForceOrTorqueValue = magnitude;
        Check(force.ForceEndEdit(), "Set force magnitude in newtons");
        var savedSupport = (ICWLoadsAndRestraints)fixture;
        var savedLoad = (ICWLoadsAndRestraints)force;
        var direction = Numbers(savedLoad.GetDirection());
        bool supportMatches = savedSupport.EntityCount == 1 && sw.IsSame(savedSupport.GetEntityAt(0, out selection), fixedFace) == 1;
        bool loadMatches = savedLoad.EntityCount == 1 && sw.IsSame(savedLoad.GetEntityAt(0, out selection), loadedFace) == 1;
        // For a normal force, GetDirection can expose either orientation of the geometric normal.
        // The signed normal load and the face sense determine the traction direction.
        bool directionMatches = direction.Length == 3 && direction.All(Finite) &&
            Math.Abs(Math.Abs(direction.Zip(appliedForce, (a, b) => a * b / magnitude).Sum()) - 1) <= 1e-7;
        Require(manager.Count == 2 && fixture.RestraintType == (int)swsRestraintType_e.swsRestraintTypeFixed
                && supportMatches
                && force.ForceType == (int)swsForceType_e.swsForceTypeNormal
                && force.Unit == (int)swsForceUnit_e.swsForceUnitNOrNm && !force.IncludeNonUniformDistribution2
                && loadMatches && directionMatches && Close(force.NormalForceOrTorqueValue, magnitude),
                "Native boundary readback differs: " + Json.Serialize(new { supportMatches, loadMatches, direction,
                    restraint_type = fixture.RestraintType, force_type = force.ForceType, force_unit = force.Unit,
                    native_force = force.NormalForceOrTorqueValue, nonuniform = force.IncludeNonUniformDistribution2,
                    expected_force_N = appliedForce, boundary_count = manager.Count }));
    }

    static void PrepareFaceForce(string requestFile, string dir) {
        string requestPath = Path.Combine(dir, "request.json");
        File.Copy(requestFile, requestPath);
        var request = ReadObject(requestPath);
        Keys(request, "model model_sha256 configuration study material fixed_face loaded_face force_N mesh",
            "centroid_tol_mm area_tol_mm2");
        string source = TextField(request, "model");
        string sourceHash = TextField(request, "model_sha256");
        string configuration = TextField(request, "configuration");
        string studyName = TextField(request, "study");
        Require(Path.IsPathRooted(source) && string.Equals(Path.GetExtension(source), ".sldprt", StringComparison.OrdinalIgnoreCase)
                && SameDigest(Hash(source), sourceHash), "Expected a pinned absolute SLDPRT source.");
        var fixedTarget = ReadPlanarFace(request["fixed_face"], "fixed_face");
        var loadTarget = ReadPlanarFace(request["loaded_face"], "loaded_face");
        var force = FaceForceVector(request["force_N"], "force_N");
        double centroidTol = request.ContainsKey("centroid_tol_mm") ? Number(request["centroid_tol_mm"], "centroid_tol_mm") : 0.001;
        double areaTol = request.ContainsKey("area_tol_mm2") ? Number(request["area_tol_mm2"], "area_tol_mm2") : 0.001;
        Require(centroidTol > 0 && areaTol > 0, "Face matching tolerances must be positive.");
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
            var clamp = BindPlanarFace(doc, faces, fixedTarget, centroidTol, areaTol, "Fixed face");
            var load = BindPlanarFace(doc, faces, loadTarget, centroidTol, areaTol, "Loaded face");
            Require(sw.IsSame(clamp.Item1, load.Item1) != 1, "Fixed and loaded faces must be distinct.");
            Write(Path.Combine(dir, "face-matches.json"), new { model, configuration, fixed_face = clamp.Item2, loaded_face = load.Item2 });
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
            ApplyNormalFaceForce(study, clamp.Item1, load.Item1, force);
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
