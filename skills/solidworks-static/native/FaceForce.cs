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
            case "read-contact-pair":
                ReadContactPair(path, dir);
                handled = true;
                return;
        }
    }

    sealed class FaceForceTarget {
        public string surface, face_id;
        public double area_mm2, radius_mm;
        public bool concave;
        public double[] centroid_mm, outward_normal, axis_direction, axis_point_mm;
    }

    sealed class FaceForceTolerances {
        public double centroid_mm, area_mm2, radius_mm, axis_offset_mm, direction;
    }

    sealed class FaceForceLoad {
        public FaceForceTarget target;
        public double[] force_N;
    }

    static FaceForceLoad[] ReadVectorFaceLoads(object raw) {
        var entries = raw as IList;
        Require(entries != null && entries.Count > 0, "loads must contain one or more face loads.");
        return entries.Cast<object>().Select((value, i) => {
            string field = "loads[" + i + "]";
            var entry = ObjectAt(value, field);
            Keys(entry, "face force_N");
            var vector = FaceForceVector(entry["force_N"], field + ".force_N");
            double magnitude = Norm(vector);
            Require(Finite(magnitude) && magnitude > 0, field + ": expected a nonzero finite total force.");
            return new FaceForceLoad { target = ReadFaceForceTarget(entry["face"], field + ".face", true), force_N = vector };
        }).ToArray();
    }

    static FaceForceTarget ReadFaceForceTarget(object raw, string field, bool typed) {
        var data = ObjectAt(raw, field);
        if (typed && data.ContainsKey("face_id")) {
            Keys(data,"face_id");
            var id=TextField(data,"face_id");
            DecodeCadId(id);
            return new FaceForceTarget { face_id=id };
        }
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
        if (target.face_id!=null) {
            var face=ResolveFaceId(doc,faces,target.face_id);
            var surface=face.IGetSurface();
            bool planar=surface.IsPlane();
            var binding=new {face_id=target.face_id,surface=planar?"plane":surface.IsCylinder()?"cylinder":"other",
                area_mm2=face.GetArea()*1e6,centroid_mm=TrimmedFaceCentroid(face,planar),
                outward_normal=planar?Numbers(face.Normal):null,
                centroid_method="mass properties of a temporary sheet of the trimmed face"};
            return Tuple.Create(face,(object)binding);
        }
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
        SetLinearIsotropicMaterial(body, input);
    }

    static void SetLinearIsotropicMaterial(ICWSolidBody body, MaterialInput input) {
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

    static void AddFaceForceSupport(ICWLoadsAndRestraintsManager manager, IFace2[] fixedFaces) {
        int code;
        manager.AddRestraint((int)swsRestraintType_e.swsRestraintTypeFixed, fixedFaces.Cast<object>().ToArray(), null, out code);
        Check(code, "Add fixed support");
    }

    static ICWLoadsAndRestraints[] ReadFaceForceBoundaries(ICWLoadsAndRestraintsManager manager, IFace2[] fixedFaces, int loadCount) {
        Require(manager.Count == loadCount + 1, "Unexpected number of fixtures and loads.");
        var items = Enumerable.Range(0, manager.Count).Select(i => {
            int error;
            var item = manager.GetLoadsAndRestraints(i, out error);
            Check(error, "Read committed boundary " + i);
            return item;
        }).ToArray();
        var support = items.Single(item => item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint);
        var selected = SavedBoundarySelections(support, null);
        Require(((ICWRestraint)support).RestraintType == (int)swsRestraintType_e.swsRestraintTypeFixed &&
            selected.Length == fixedFaces.Length && fixedFaces.All(face => selected.Count(entity => sw.IsSame(entity, face) == 1) == 1),
            "Saved fixed support does not match the selected faces.");
        var loads = items.Where(item => item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce).ToArray();
        Require(loads.Length == loadCount, "Unexpected number of saved face forces.");
        return loads;
    }

    sealed class UniformFaceForceReading {
        public IFace2 face;
        public double[] force_N;
        public bool[] components_enabled;
    }

    static double[] PlanarNormalResultant(double signedForce, double[] outward, double[] axis) {
        if (!Finite(signedForce) || outward == null || axis == null || outward.Length != 3 || axis.Length != 3 ||
            !outward.All(Finite) || !axis.All(Finite) || Math.Abs(Norm(outward) - 1) > 1e-7 ||
            Math.Abs(Norm(axis) - 1) > 1e-7 || Math.Abs(Math.Abs(FaceForceDot(axis, outward)) - 1) > 1e-7) return null;
        // The native scalar is positive into the face. Either sense of the reported axis is collinear.
        return outward.Select(v => -signedForce * v).ToArray();
    }

    static UniformFaceForceReading ReadUniformFaceForce(ICWLoadsAndRestraints item, IFeature basis) {
        var force = (ICWForce)item;
        bool normal = force.ForceType == (int)swsForceType_e.swsForceTypeNormal;
        Require((normal || force.ForceType == (int)swsForceType_e.swsForceTypeForceOrMoment) &&
                force.Unit == (int)swsForceUnit_e.swsForceUnitNOrNm && !force.IncludeNonUniformDistribution2,
                "Expected a uniform face force in newtons on " + item.Name);

        object reference = null;
        if (!normal) {
            int selectionType;
            reference = item.GetReferenceGeometry(out selectionType);
            Require(reference != null && basis != null && sw.IsSame(reference, basis) == 1,
                    "Expected the global XY force reference on " + item.Name);
        }
        var selections = SavedBoundarySelections(item, reference)
            .Where(entity => reference == null || sw.IsSame(entity, reference) != 1).ToArray();
        var face = selections.Length == 1 ? selections[0] as IFace2 : null;
        Require(face != null, "Expected one selected face on " + item.Name);
        var surface = face.IGetSurface();
        double[] vector;
        bool[] enabled = null;
        if (normal) {
            Require(surface.IsPlane(), "Expected a plane for the normal force on " + item.Name);
            vector = PlanarNormalResultant(force.NormalForceOrTorqueValue, Numbers(face.Normal), Numbers(item.GetDirection()));
            Require(vector != null, "Invalid saved normal force direction on " + item.Name);
        } else {
            bool fx, fy, fz, mx, my, mz;
            double x, y, z, ignoredX, ignoredY, ignoredZ;
            force.GetForceComponentValues2(out fx, out fy, out fz, out x, out y, out z);
            force.GetMomentComponentValues2(out mx, out my, out mz, out ignoredX, out ignoredY, out ignoredZ);
            Require(!mx && !my && !mz, "Applied moments are outside the face-force audit on " + item.Name);
            enabled = new[] { fx, fy, fz };
            vector = new[] { fx ? x : 0, fy ? y : 0, fz ? z : 0 };
        }
        double magnitude = Norm(vector);
        Require(Finite(magnitude) && magnitude > 0, "Invalid total face force on " + item.Name);
        return new UniformFaceForceReading { face = face, force_N = vector, components_enabled = enabled };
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
        int code;
        AddFaceForceSupport(manager, fixedFaces);
        var force = manager.AddForce3((int)swsForceType_e.swsForceTypeNormal,
            (int)swsSelectionType_e.swsSelectionFaceEdgeVertexPoint, -1, 0, 0, 0, new double[0], new double[0],
            false, false, 0, 0, 0, magnitude, Enumerable.Repeat(1.0, 6).ToArray(), false, false,
            new object[] { loadedFace }, null, false, out code);
        Check(code, "Add uniform total face force");
        force.ForceBeginEdit();
        force.Unit = (int)swsForceUnit_e.swsForceUnitNOrNm;
        force.NormalForceOrTorqueValue = signedMagnitude;
        Check(force.ForceEndEdit(), "Set signed normal force in newtons");
        var savedLoad = ReadFaceForceBoundaries(manager, fixedFaces, 1).Single();
        var observed = ReadUniformFaceForce(savedLoad, null);
        double normalComponent = FaceForceDot(observed.force_N, normal);
        Require(observed.components_enabled == null && sw.IsSame(observed.face, loadedFace) == 1 &&
                Close(normalComponent, -signedMagnitude) && Math.Sign(normalComponent) == -Math.Sign(signedMagnitude),
                "Saved normal force differs from the requested face or load.");
    }

    static void AddVectorFaceForce(ICWLoadsAndRestraintsManager manager, IFeature basis, IFace2 face, double[] vector) {
        int componentMask = (vector[0] != 0 ? 1 : 0) | (vector[1] != 0 ? 2 : 0) | (vector[2] != 0 ? 4 : 0);
        int code;
        // The global XY plane has the identity basis. One native feature carries one total force.
        manager.AddForce3((int)swsForceType_e.swsForceTypeForceOrMoment,
            (int)swsSelectionType_e.swsSelectionFaceEdgeVertexPoint, 2, 0, 0, 0, new double[0], new double[0],
            false, false, 0, 0, componentMask, 0, vector.Concat(new double[3]).ToArray(), false, false,
            new object[] { face }, basis, false, out code);
        Check(code, "Add uniform vector face force");
    }

    static void ApplyVectorFaceForces(ICWStudy study, IFeature basis, IFace2[] fixedFaces, IFace2[] loadedFaces,
                                      FaceForceLoad[] loads) {
        var manager = study.LoadsAndRestraintsManager;
        AddFaceForceSupport(manager, fixedFaces);
        for (int i = 0; i < loads.Length; i++)
            AddVectorFaceForce(manager, basis, loadedFaces[i], loads[i].force_N);

        var matched = new HashSet<int>();
        foreach (var item in ReadFaceForceBoundaries(manager, fixedFaces, loads.Length)) {
            var observed = ReadUniformFaceForce(item, basis);
            int index = Array.FindIndex(loadedFaces, face => sw.IsSame(face, observed.face) == 1);
            Require(index >= 0 && matched.Add(index), "Unexpected or repeated loaded face on " + item.Name);
            var expected = loads[index].force_N;
            Require(observed.components_enabled != null && observed.components_enabled.SequenceEqual(expected.Select(v => v != 0)) &&
                VectorDifference(observed.force_N, expected) <= 1e-7 * Norm(expected),
                "Saved force components differ: " + Json.Serialize(new { item.Name, observed.force_N, expected }));
        }
    }

    static void PrepareFaceForce(string requestFile, string dir) {
        string requestPath = Path.Combine(dir, "request.json");
        File.Copy(requestFile, requestPath);
        var request = ReadObject(requestPath);
        Keys(request, "model model_sha256 configuration study material mesh",
            "fixed_face fixed_faces loaded_face force_N loads centroid_tol_mm area_tol_mm2 radius_tol_mm axis_offset_tol_mm direction_tol");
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
        bool vectorLoads = request.ContainsKey("loads");
        Require(vectorLoads ? !request.ContainsKey("loaded_face") && !request.ContainsKey("force_N") :
            request.ContainsKey("loaded_face") && request.ContainsKey("force_N"),
            "Specify loads or the legacy loaded_face and force_N pair.");
        var loadInputs = vectorLoads ? ReadVectorFaceLoads(request["loads"]) : new[] { new FaceForceLoad {
            target = ReadFaceForceTarget(request["loaded_face"], "loaded_face", false),
            force_N = FaceForceVector(request["force_N"], "force_N") } };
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
            var loads = loadInputs.Select((target, i) => BindFaceForceTarget(doc, faces, target.target, tolerance,
                "Loaded face " + (i + 1))).ToArray();
            var selected = clamps.Concat(loads).Select(row => row.Item1).ToArray();
            for (int i = 0; i < selected.Length; i++)
                Require(selected.Take(i).All(face => sw.IsSame(face, selected[i]) != 1),
                    "Fixed and loaded face targets must match distinct native faces.");
            var faceEvidence = new Dictionary<string, object> { { "model", model }, { "configuration", configuration } };
            if (legacy) faceEvidence.Add("fixed_face", clamps[0].Item2);
            else faceEvidence.Add("fixed_faces", clamps.Select(item => item.Item2).ToArray());
            if (vectorLoads) faceEvidence.Add("loaded_faces", loads.Select((item, i) => new {
                face = item.Item2, force_N = loadInputs[i].force_N }).ToArray());
            else faceEvidence.Add("loaded_face", loads[0].Item2);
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
            var fixedFaces = clamps.Select(item => item.Item1).ToArray();
            if (vectorLoads) ApplyVectorFaceForces(study, GlobalXY(doc), fixedFaces,
                loads.Select(item => item.Item1).ToArray(), loadInputs);
            else ApplyNormalFaceForce(study, fixedFaces, loads[0].Item1, loadInputs[0].force_N);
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
