using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static ICWStudy SelectSavedStudy(IModelDoc2 doc, string name, string configuration) {
        var manager = sim.ActiveDoc.StudyManager;
        var indices = Enumerable.Range(0, manager.StudyCount).Where(i => {
            var s = manager.GetStudy(i);
            return s.AnalysisType == 0 && s.MeshType == 0 && (name == null || s.Name == name)
                && (configuration == null || s.ConfigurationName == configuration);
        }).ToArray();
        Require(indices.Length == 1, "Found " + indices.Length + " matching solid static studies. Use inspect and select the saved study/configuration.");
        var selected = manager.GetStudy(indices[0]);
        var studyName = selected.Name;
        var config = selected.ConfigurationName;
        Require(doc.ConfigurationManager.ActiveConfiguration.Name == config || doc.ShowConfiguration2(config), "Cannot activate configuration " + config);
        manager = sim.ActiveDoc.StudyManager;
        manager.ActiveStudy = indices[0];
        selected = manager.GetStudy(manager.ActiveStudy);
        Require(selected.Name == studyName && selected.ConfigurationName == config
            && doc.ConfigurationManager.ActiveConfiguration.Name == config, "Active study/configuration mismatch.");
        return selected;
    }

    static object DescribeSelection(IModelDoc2 doc, object entity) {
        var face = entity as IFace2;
        var reference = entity == null ? null : doc.Extension.GetPersistReference3(entity) as byte[];
        if (face == null) return new { kind = "other", persist_ref = reference };
        var surface = face.IGetSurface();
        var feature = face.IGetFeature();
        bool planar = surface.IsPlane();
        var shape = planar ? "plane" : surface.IsCylinder() ? "cylinder" : "other";
        var sphereParams = shape == "other"
            ? ReadOptionalShellArray(() => surface.IsSphere() ? surface.SphereParams : null, 4)
            : null;
        var sphere = sphereParams != null && sphereParams[3] > 0
            ? new { center_m = sphereParams.Take(3).ToArray(), radius_m = sphereParams[3] }
            : null;
        return new { kind = "face", feature = feature == null ? null : feature.Name,
            surface = sphere == null ? shape : "sphere",
            area_m2 = face.GetArea(), box_m = Numbers(face.GetBox()),
            normal = planar ? Numbers(face.Normal) : null,
            plane_point_m = planar ? Numbers(surface.PlaneParams).Skip(3).Take(3).ToArray() : null,
            persist_ref = reference, sphere };
    }

    static double[] SavedGravityAcceleration(ICWGravity gravity) {
        double x, y, z;
        gravity.GetGravitationalAcclerationValues(out x, out y, out z);
        var acceleration = new[] {x, y, z};
        Require(acceleration.All(Finite), "Saved gravity acceleration is not finite.");
        return acceleration;
    }

    sealed class SavedPressure {
        public string kind = "pressure";
        public int pressure_type_code, unit_code;
        public string pressure_type, unit;
        public double value;
        public bool reverse_direction, nonuniform;
        public int? direction_type, equation_coordinate_type, equation_linear_unit, equation_angular_unit;
        public string equation, equation_frame_name;
        public double[] equation_frame_transform;
    }

    static SavedPressure ReadSavedPressure(IModelDoc2 doc, ICWPressure pressure) {
        int closeCode;
        var result = ReadSavedPressure(doc,pressure,out closeCode);
        Check(closeCode, "Close saved pressure readback");
        return result;
    }

    static SavedPressure ReadSavedPressure(IModelDoc2 doc, ICWPressure pressure, out int closeCode) {
        // A newly enumerated COM pressure can expose default direction and equation data
        // until the saved property set is loaded. Read without calling any setters.
        pressure.PressureBeginEdit();
        try {
            int type = pressure.PressureType, unit = pressure.Unit;
            var result = new SavedPressure {
                pressure_type_code = type, pressure_type = ((swsPressureType_e)type).ToString(),
                unit_code = unit, unit = ((swsStrengthUnit_e)unit).ToString(), value = pressure.Value,
                reverse_direction = pressure.ReverseDirection2, nonuniform = pressure.IncludeNonUniformDistribution2
            };
            if (type == (int)swsPressureType_e.swsPressureTypeUseReferenceGeometry)
                result.direction_type = pressure.DirectionType;
            if (result.nonuniform) {
                result.equation = pressure.Equation;
                result.equation_coordinate_type = pressure.CoordSystemType;
                result.equation_linear_unit = pressure.EquationLinearUnit;
                if (result.equation_coordinate_type == (int)swsCoordinateType_e.swsCoordinateTypeSpherical ||
                    result.equation_coordinate_type == (int)swsCoordinateType_e.swsCoordinateTypeCylindrical)
                    result.equation_angular_unit = pressure.EquationAngularUnit;
                var frame = pressure.GetCoordinateSystem() as IFeature;
                if (frame != null) {
                    result.equation_frame_name = frame.Name;
                    var transform = doc.Extension.GetCoordinateSystemTransformByName(frame.Name);
                    if (transform != null) result.equation_frame_transform = Numbers(transform.ArrayData);
                }
            }
            return result;
        } finally {
            closeCode = pressure.PressureEndEdit();
        }
    }

    const int PrescribedTemperatureType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeTemperature;

    static object ReadSavedZeroStrainTemperature(ICWStaticStudyOptions options) {
        double value;
        int unit;
        options.GetZeroStrainTemperature(out value, out unit);
        Require(Finite(value), "Zero-strain temperature is not finite.");
        return new { value, unit_code = unit, unit = ((swsTemperatureUnit_e)unit).ToString() };
    }

    static object SavedBoundaryParameters(IModelDoc2 doc, ICWLoadsAndRestraints item) {
        if (item.Type == 35) { // Elastic support, exposed through ICWElasticConnector.
            var s = (ICWElasticConnector)item;
            return new { kind = "elastic_support", unit = ((swsUnit_e)s.Unit).ToString(),
                stiffness_type = ((swsStiffnessType_e)s.StiffnessType).ToString(),
                normal_stiffness = s.NormalStiffnessValue, shear_stiffness = s.ShearStiffnessValue };
        }
        if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint) {
            var r = (ICWRestraint)item;
            bool tx, ty, tz, rx, ry, rz;
            double x, y, z, ax, ay, az;
            r.GetTranslationComponentsValues2(out tx, out ty, out tz, out x, out y, out z);
            r.GetRotationComponentsValues2(out rx, out ry, out rz, out ax, out ay, out az);
            return new { kind = "restraint", restraint_type = ((swsRestraintType_e)r.RestraintType).ToString(),
                unit_code = r.Unit, coordinate_type = r.GetCoordinateType(),
                translation_enabled = new[] {tx, ty, tz}, translation = new[] {x, y, z},
                rotation_enabled = new[] {rx, ry, rz}, rotation = new[] {ax, ay, az} };
        }
        if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce) {
            var f = (ICWForce)item;
            bool tx, ty, tz, rx, ry, rz;
            double x, y, z, ax, ay, az;
            f.GetForceComponentValues2(out tx, out ty, out tz, out x, out y, out z);
            f.GetMomentComponentValues2(out rx, out ry, out rz, out ax, out ay, out az);
            return new { kind = "force", force_type = ((swsForceType_e)f.ForceType).ToString(),
                unit = ((swsForceUnit_e)f.Unit).ToString(), normal_force_or_torque = f.NormalForceOrTorqueValue,
                components_enabled = new[] {tx, ty, tz}, components = new[] {x, y, z},
                moments_enabled = new[] {rx, ry, rz}, moments = new[] {ax, ay, az},
                nonuniform = f.IncludeNonUniformDistribution2 };
        }
        if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypePressure) {
            return ReadSavedPressure(doc, (ICWPressure)item);
        }
        if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeGravity) {
            var gravity = (ICWGravity)item;
            return new { kind = "body_gravity", unit_code = gravity.Unit,
                acceleration_in_reference_frame = SavedGravityAcceleration(gravity) };
        }
        if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeCentrifugal) {
            var load = (ICWCentriFugalForce)item;
            int unit = load.Unit;
            double speed = load.AngularVelocity, acceleration = load.AngularAcceleration;
            Require(Finite(speed) && Finite(acceleration),"Saved centrifugal kinematics are not finite.");
            bool si = unit == (int)swsUnitSystem_e.swsUnitSystemSI;
            return new { kind = "centrifugal", unit_system_code = unit,
                unit_system = ((swsUnitSystem_e)unit).ToString(), angular_velocity_raw = speed,
                angular_acceleration_raw = acceleration, angular_velocity_rad_s = si ? (double?)speed : null,
                angular_acceleration_rad_s2 = si ? (double?)acceleration : null, use_time_curve = load.UseTimeCurve2 };
        }
        if (item.Type == PrescribedTemperatureType) {
            var temperature = (ICWTemperature)item;
            var value = temperature.TemperatureValue;
            var unit = temperature.Unit;
            var type = temperature.TemperatureType;
            Require(Finite(value), "Saved temperature is not finite.");
            return new { kind = "temperature", value, unit_code = unit, unit = ((swsTemperatureUnit_e)unit).ToString(),
                temperature_type_code = type, temperature_type = ((swsTemperatureType_e)type).ToString(),
                time_curve = temperature.UseTimeCurve2 };
        }
        return new { kind = "native_definition_not_expanded", native_type = item.Type };
    }

    static bool CanReadSavedRestraintReference(ICWLoadsAndRestraints item, int faceCount) {
        if (item.Type != (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint) return false;
        var type = (swsRestraintType_e)((ICWRestraint)item).RestraintType;
        return type == swsRestraintType_e.swsRestraintTypeReferenceGeometry ||
               (faceCount == 1 && type == swsRestraintType_e.swsRestraintTypeFixed);
    }

    static object[] SavedBoundarySelections(ICWLoadsAndRestraints item, object reference) {
        bool selectedDirection = reference != null &&
            item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce &&
            ((ICWForce)item).ForceType == (int)swsForceType_e.swsForceTypeForceOrMoment;
        var selections = new List<object>();
        int count = item.EntityCount;
        bool wholeBodyGravity = reference != null && count == 1 &&
            item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeGravity;
        for (int i = 0; i < count; i++) {
            int selectionType;
            var entity = item.GetEntityAt(i, out selectionType);
            // SOLIDWORKS can expose a trailing empty reference slot on a selected-direction force.
            if (entity == null && selectedDirection && i == count - 1 && selectionType == 0 &&
                selections.Any(selected => sw.IsSame(selected, reference) != 1)) continue;
            // A saved torque can have a planar load face and a separate cylindrical axis reference.
            if (entity == null && count == 2 && i == 1 && selectionType == 0 && selections.Count == 1 &&
                item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce &&
                ((ICWForce)item).ForceType == (int)swsForceType_e.swsForceTypeTorque) {
                var loadFace = selections[0] as IFace2;
                var axisFace = reference as IFace2;
                if (loadFace != null && axisFace != null && loadFace.IGetSurface().IsPlane() &&
                    axisFace.IGetSurface().IsCylinder() && sw.IsSame(loadFace, axisFace) == 0) continue;
            }
            // Whole-body gravity can have one empty slot in addition to its separate reference geometry.
            if (entity == null && wholeBodyGravity && selectionType == 0) continue;
            // A saved face fixture can expose its separate reference plane as a trailing empty slot.
            if (entity == null && i == count - 1 && selectionType == 0 && selections.Count > 0 &&
                selections.All(selected => selected is IFace2) && CanReadSavedRestraintReference(item, selections.Count)) {
                int referenceType;
                var plane = (reference ?? item.GetReferenceGeometry(out referenceType)) as IFeature;
                if (plane != null && plane.GetTypeName2() == "RefPlane") continue;
            }
            Require(entity != null, "Missing entity on " + item.Name);
            selections.Add(entity);
        }
        return selections.ToArray();
    }

    static double[] SavedPlanarNormalBaseForce(ICWLoadsAndRestraints item, object[] selected, double[] axis) {
        if (item.Type != (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce || item.State != 0 ||
            selected.Length != 1 || axis == null) return null;
        var face = selected[0] as IFace2;
        var force = (ICWForce)item;
        if (face == null || force.ForceType != (int)swsForceType_e.swsForceTypeNormal ||
            force.Unit != (int)swsForceUnit_e.swsForceUnitNOrNm || force.IncludeNonUniformDistribution2 ||
            !face.IGetSurface().IsPlane()) return null;
        return PlanarNormalResultant(force.NormalForceOrTorqueValue, Numbers(face.Normal), axis);
    }

    static object SavedDefinition(IModelDoc2 doc, ICWStudy study) {
        // Read static options before enumerating material and boundary COM objects.
        var options = study.StaticStudyOptions;
        var solverType = options.SolverType;
        var largeDisplacement = options.LargeDisplacement2;
        var softSprings = options.UseSoftSpring2;
        var inertialRelief = options.UseInertialRelief2;
        var thermalResults = options.ThermalResults;
        var flowPressure = options.CheckFlowPressure;
        var manager = study.LoadsAndRestraintsManager;
        var boundaries = new ICWLoadsAndRestraints[manager.Count];
        int code;
        for (int i = 0; i < boundaries.Length; i++) {
            boundaries[i] = manager.GetLoadsAndRestraints(i, out code);
            Check(code, "Read boundary " + i);
        }
        bool hasPrescribedTemperature = boundaries.Any(item => item.Type == PrescribedTemperatureType);
        var zeroStrainTemperature = hasPrescribedTemperature ? ReadSavedZeroStrainTemperature(options) : null;

        var components = study.SolidManager;
        Require(components.ComponentCount == 1, "This adapter expects a part.");
        var component = components.GetComponentAt(0, out code);
        Check(code, "Read simulation component");
        var materials = new List<object>();
        var propertyNames = new List<string> {"EX", "NUXY", "DENS", "SIGYLD"};
        if (hasPrescribedTemperature) propertyNames.Add("ALPX");
        for (int i = 0; i < component.SolidBodyCount; i++) {
            var body = component.GetSolidBodyAt(i, out code);
            Check(code, "Read simulation body");
            var material = body.GetSolidBodyMaterial();
            Require(material != null, "Missing material on " + body.SolidBodyName);
            var properties = new Dictionary<string,object>();
            foreach (var key in propertyNames) {
                bool curve;
                var value = material.GetPropertyByName2(0, key, out curve);
                properties[key] = new { value, temperature_curve = curve };
            }
            materials.Add(new { body = body.SolidBodyName, name = material.MaterialName,
                model_type = ((swsMaterialModelType_e)material.ModelType).ToString(), properties_SI = properties });
        }
        var definitions = new List<object>();
        foreach (var item in boundaries) {
            int selectionType;
            var reference = item.GetReferenceGeometry(out selectionType);
            var selections = SavedBoundarySelections(item, reference);
            var selected = selections.Select(entity => DescribeSelection(doc, entity)).ToArray();
            // A scalar temperature has no direction. The generic COM getter can raise RPC_E_SERVERFAULT.
            var direction = item.Type == PrescribedTemperatureType ? null : item.GetDirection() as Array;
            var axis = direction == null ? null : Numbers(direction);
            definitions.Add(new { name = item.Name, type_code = item.Type, state_raw = item.State, selected,
                reference = reference == null ? null : DescribeSelection(doc, reference),
                direction_raw = axis, normal_face_base_force_N_global = SavedPlanarNormalBaseForce(item, selections, axis),
                parameters = SavedBoundaryParameters(doc, item) });
        }
        return new { study = study.Name, configuration = study.ConfigurationName, materials, boundaries = definitions,
            solver_type = solverType, large_displacement = largeDisplacement, soft_springs = softSprings,
            inertial_relief = inertialRelief, thermal_results = thermalResults, flow_pressure = flowPressure,
            zero_strain_temperature = zeroStrainTemperature,
            contact_sets = study.ContactManager.ContactSetCount, component_contacts = study.ContactManager.ContactComponentCount };
    }

    sealed class SavedReading {
        public int nodes, elements;
        public SavedMaximum ures_max_mm, von_nodal_max_MPa;
        public SupportReaction[] support_reactions;
    }

    static SupportReaction[] SavedSupportReactions(ICWStudy study) {
        var groups = new List<SupportReaction>();
        var manager = study.LoadsAndRestraintsManager;
        for (int i = 0; i < manager.Count; i++) {
            int code;
            var item = manager.GetLoadsAndRestraints(i, out code);
            Check(code, "Read support");
            if (item.Type != 35 && item.Type != (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint) continue;
            var row = new SupportReaction { name = item.Name };
            try {
                var faces = SavedBoundarySelections(item, null);
                Require(faces.Length > 0, "Empty support selection.");
                Require(faces.All(face => face is IFace2), "Reaction query expects face selections.");
                object combined, perFace;
                study.Results.GetReactionForcesAndMomentsWithSelections(1, null, 0, faces, out combined, out perFace, out code);
                Check(code, "Selected reaction");
                var data = Numbers(combined);
                Require(data.Length == 16 && data.Take(3).All(Finite), "Unexpected selected/model reaction array.");
                row.force_N = data.Take(3).ToArray();
            } catch (Exception ex) {
                // Other result channels can still be measured on a study without reactions.
                row.detail = ex.Message;
            }
            groups.Add(row);
        }
        return groups.ToArray();
    }

    static double[] NativeExtrema(object data, int code) {
        Check(code, "Read native extrema");
        var values = Numbers(data);
        Require(values.Length == 4 && values.All(Finite), "Invalid extrema array.");
        return values;
    }

    static SavedMaximum LocateExtremum(ICWMesh mesh, double[] values, int offset) {
        var id = values[offset];
        Require(id >= 1 && id == Math.Truncate(id), "Invalid extremum node.");
        int node = checked((int)id);
        double x, y, z;
        Check(mesh.GetNodeLocation(node, out x, out y, out z), "Locate extremum node");
        var xyz = new[] {x, y, z};
        Require(xyz.All(Finite), "Invalid node coordinates.");
        return new SavedMaximum { node = node, value = values[offset+1], xyz_m = xyz };
    }

    static SavedMaximum Maximum(ICWMesh mesh, object data, int code) {
        return LocateExtremum(mesh, NativeExtrema(data, code), 2);
    }

    sealed class SavedComponentExtrema {
        public string schema = "saved-static-displacement-component/1",
            coordinate_frame = "model_global", region = "all_mesh_nodes", unit = "mm";
        public int step = 1;
        public string component, cwr, cwr_sha256;
        public SavedMaximum minimum, maximum;
    }

    static SavedComponentExtrema ReadSavedComponent(ICWStudy study, string component, string cwr, string digest) {
        int kind = (int)(swsDisplacementComponent_e)Enum.Parse(typeof(swsDisplacementComponent_e),
            "swsDisplacementComponent" + component);
        int code;
        var raw = study.Results.GetMinMaxDisplacement(kind, 1, null,
            (int)swsLinearUnit_e.swsLinearUnitMillimeters, out code);
        var values = NativeExtrema(raw, code);
        Require(values[1] <= values[3], "Reversed signed displacement extrema.");
        var mesh = study.Mesh;
        return new SavedComponentExtrema {
            component = component, cwr = Path.GetFileName(cwr), cwr_sha256 = digest,
            minimum = LocateExtremum(mesh, values, 0), maximum = LocateExtremum(mesh, values, 2)
        };
    }

    static SavedReading ReadSavedResults(ICWStudy study) {
        var mesh = study.Mesh;
        var results = study.Results;
        Require(results != null, "No result object after solve.");
        int code;
        var u = results.GetMinMaxDisplacement((int)swsDisplacementComponent_e.swsDisplacementComponentURES, 1, null,
            (int)swsLinearUnit_e.swsLinearUnitMillimeters, out code);
        var displacement = Maximum(mesh, u, code);
        return new SavedReading { nodes = mesh.NodeCount, elements = mesh.ElementCount,
            ures_max_mm = displacement, von_nodal_max_MPa = ReadSolidStress(study, swsStressComponent_e.swsStressComponentVON),
            support_reactions = SavedSupportReactions(study) };
    }

    static SavedMaximum ReadSolidStress(ICWStudy study, swsStressComponent_e component) {
        int code;
        var values = study.Results.GetMinMaxStress((int)component, 0, 1, null,
            (int)swsStrengthUnit_e.swsStrengthUnitNewtonPerSquareMillimeter, out code);
        return Maximum(study.Mesh, values, code);
    }

    static void SelectEquationSolver(ICWStudy study,int? listingSolver) {
        if (!listingSolver.HasValue) return;
        int requested = (int)(listingSolver.Value == 5 ? swsSolverType_e.swsSolverTypeINTEL : swsSolverType_e.swsSolverTypeFFEPlus);
        study.StaticStudyOptions.SolverType = requested;
        Require(study.StaticStudyOptions.SolverType == requested, "Equation solver setting was not applied to the working study.");
    }

    static int? ActualListingSolver(string listing) {
        if (listing == null || !File.Exists(listing)) return null;
        foreach (string line in File.ReadLines(listing)) {
            var match = Regex.Match(line, @"\(FISOL\)\s*=\s*(\d+)\s*$");
            if (match.Success) return int.Parse(match.Groups[1].Value);
        }
        return null;
    }

    sealed class SavedMeshAttempt {
        public int code, mesher, quality, nodes, elements;
        public double size_m, tolerance_m;
        public double? curvature_min_m, curvature_max_m;
        public bool failed;
    }

    static SavedMeshAttempt CreateSavedMesh(ICWStudy study, ICWMesh mesh, int metres, double size, double tolerance,
                                           bool captureCurvatureLengths) {
        int code = study.CreateMesh(metres, size, tolerance);
        var result = new SavedMeshAttempt { code = code, mesher = mesh.MesherType, quality = mesh.Quality,
            nodes = mesh.NodeCount, elements = mesh.ElementCount, size_m = size, tolerance_m = tolerance,
            failed = mesh.IsMeshFailed2 };
        if (captureCurvatureLengths && result.mesher != (int)swsMesherType_e.swsMesherTypeStandard) {
            double minimum = mesh.MinElementSize, maximum = mesh.MaxElementSize;
            result.curvature_min_m = Finite(minimum) ? (double?)minimum : null;
            result.curvature_max_m = Finite(maximum) ? (double?)maximum : null;
        }
        return result;
    }

    static SavedMeshAttempt CreateUnmeshedCurvatureMesh(ICWStudy study, ICWMesh mesh, int metres,
                                                       double globalSizeMm, double scale, string directory) {
        int state = mesh.MeshState, mesher = mesh.MesherType, quality = mesh.Quality;
        int controls = mesh.MeshControlCount;
        Require(state == (int)swsMeshState_e.swsMeshStateNoMesh &&
                mesher == (int)swsMesherType_e.swsMesherTypeAlternate && controls == 0 &&
                mesh.NodeCount == 0 && mesh.ElementCount == 0 && !mesh.SaveSettingsWithoutMeshing2 &&
                mesh.ElementSize == 0 && mesh.Tolerance == 0 && mesh.MinElementSize == 0 && mesh.MaxElementSize == 0,
            "unmeshed_global_size_mm requires an unmeshed curvature study with empty sizes and no mesh controls.");

        double recommendedMaximum, recommendedMinimum;
        mesh.GetDefaultMaxAndMinElementSize(metres, out recommendedMaximum, out recommendedMinimum);
        Require(Finite(recommendedMaximum) && Finite(recommendedMinimum) && recommendedMinimum > 0 &&
                recommendedMinimum <= recommendedMaximum, "No positive native curvature mesh minimum.");
        double maximum = globalSizeMm / 1000 * scale;
        double minimum = recommendedMinimum * scale;
        Require(Finite(maximum) && Finite(minimum) && minimum > 0 && minimum <= maximum,
            "The scaled global size must accommodate the native curvature mesh minimum.");

        mesh.MinElementSize = minimum;
        mesh.MaxElementSize = maximum;
        SavedMeshAttempt result = null;
        try {
            // The curvature mesher interprets the two length arguments as maximum and minimum.
            result = CreateSavedMesh(study, mesh, metres, maximum, minimum, true);
            if (result.code == 0)
                Require(mesh.Unit == metres && result.mesher == mesher && result.quality == quality &&
                        result.curvature_min_m.HasValue && Close(result.curvature_min_m.Value, minimum) &&
                        result.curvature_max_m.HasValue && Close(result.curvature_max_m.Value, maximum),
                    "Curvature mesh lengths or options differ after meshing.");
            return result;
        } finally {
            Write(Path.Combine(directory, "mesh-length-basis.json"), new {
                schema = "saved-static-unmeshed-curvature/1", mesh_scale = scale, nominal_global_size_mm = globalSizeMm,
                source_mesh_state = state, source_mesher = mesher, source_quality = quality, source_controls = controls,
                native_recommended_maximum_m = recommendedMaximum, native_recommended_minimum_m = recommendedMinimum,
                result
            });
        }
    }

    static SavedMeshAttempt CreateRerunMesh(ICWStudy study, ICWMesh mesh, int metres, double scale,
                                            double? unmeshedGlobalSize, double? fallbackRatio, string directory) {
        if (unmeshedGlobalSize.HasValue)
            return CreateUnmeshedCurvatureMesh(study, mesh, metres, unmeshedGlobalSize.Value, scale, directory);

        var size = mesh.ElementSize * scale;
        var tolerance = mesh.Tolerance * scale;
        Require(Finite(size) && size > 0 && Finite(tolerance) && tolerance > 0, "Missing stored mesh lengths.");
        if (scale != 1 && mesh.MesherType != 0) {
            var min = mesh.MinElementSize * scale;
            var max = mesh.MaxElementSize * scale;
            Require(min > 0 && max >= min, "Invalid curvature mesh sizes.");
            // Keep the interval valid while changing both bounds.
            if (scale < 1) { mesh.MinElementSize = min; mesh.MaxElementSize = max; }
            else { mesh.MaxElementSize = max; mesh.MinElementSize = min; }
        }
        if (!fallbackRatio.HasValue) return CreateSavedMesh(study, mesh, metres, size, tolerance, false);

        int originalMesher = mesh.MesherType, originalQuality = mesh.Quality, controls = mesh.MeshControlCount;
        var first = CreateSavedMesh(study, mesh, metres, size, tolerance, true);

        const int standard = (int)swsMesherType_e.swsMesherTypeStandard;
        const int highQuality = (int)swsMeshQuality_e.swsMeshQualityHigh;
        const int curvature = (int)swsMesherType_e.swsMesherTypeAlternate;
        bool firstCreatedCwr = Directory.GetFiles(directory, "*.cwr").Length != 0;
        // Code 8 is observed in this particular failed CreateMesh path. Other native stages have their own codes.
        bool eligible = first.code == 8 && originalMesher == standard && first.mesher == standard &&
            originalQuality == highQuality && first.quality == highQuality && controls == 0 &&
            first.failed && first.nodes == 0 && first.elements == 0 && !firstCreatedCwr;
        SavedMeshAttempt retry = null;
        try {
            if (!eligible) return first;
            double minimum = size * fallbackRatio.Value;
            Require(Finite(minimum) && minimum > 0 && minimum < size, "Invalid curvature fallback mesh lengths.");
            mesh.MesherType = curvature;
            mesh.Quality = highQuality;
            mesh.MinElementSize = minimum;
            mesh.MaxElementSize = size;
            mesh.SaveSettingsWithoutMeshing2 = false;
            retry = CreateSavedMesh(study, mesh, metres, size, minimum, true);
            if (retry.code == 0)
                Require(retry.mesher == curvature && retry.quality == highQuality &&
                    retry.curvature_min_m.HasValue && Close(retry.curvature_min_m.Value, minimum) &&
                    retry.curvature_max_m.HasValue && Close(retry.curvature_max_m.Value, size),
                    "Curvature fallback mesher, quality, or size readback differs.");
            return retry;
        } finally {
            Write(Path.Combine(directory, "mesh-recovery.json"), new { min_to_max_ratio = fallbackRatio.Value,
                original_mesher = originalMesher, original_quality = originalQuality, mesh_controls = controls,
                first_created_cwr = firstCreatedCwr, eligible, first, retry });
        }
    }

    static void RerunSavedStudy(string requestPath, string dir) {
        var frozen = Path.Combine(dir, "request.json");
        File.Copy(requestPath, frozen);
        var request = ReadObject(frozen);
        Keys(request, "model", "configuration study model_sha256 mesh_scale equation_solver curvature_fallback_min_ratio displacement_component unmeshed_global_size_mm");
        int? requestedSolver = RequestedListingSolver(request);
        var component = RequestedDisplacementComponent(request);
        var unmeshedGlobalSize = RequestedUnmeshedGlobalSize(request);
        var model = TextField(request, "model");
        Require(Path.IsPathRooted(model) && string.Equals(Path.GetExtension(model), ".sldprt", StringComparison.OrdinalIgnoreCase), "Expected an absolute SLDPRT path.");
        var sourceHash = Hash(model);
        if (request.ContainsKey("model_sha256"))
            Require(SameDigest(sourceHash, TextField(request, "model_sha256")), "Approved model hash differs.");
        var studyName = request.ContainsKey("study") ? TextField(request, "study") : null;
        var config = request.ContainsKey("configuration") ? TextField(request, "configuration") : null;
        var scale = request.ContainsKey("mesh_scale") ? Number(request["mesh_scale"], "mesh_scale") : 1.0;
        Require(scale > 0, "mesh_scale must be positive.");
        double? fallbackRatio = null;
        if (request.ContainsKey("curvature_fallback_min_ratio")) {
            fallbackRatio = Number(request["curvature_fallback_min_ratio"], "curvature_fallback_min_ratio");
            Require(fallbackRatio.Value > 0 && fallbackRatio.Value < 1,
                "curvature_fallback_min_ratio must be between zero and one (exclusive).");
        }
        var copy = Path.Combine(dir, "work_" + Guid.NewGuid().ToString("N").Substring(0, 12) + ".sldprt");
        File.Copy(model, copy);
        File.SetAttributes(copy, FileAttributes.Normal);
        Require(SameDigest(sourceHash, Hash(copy)), "Input changed during copying.");
        bool owned;
        var doc = OpenPart(copy, false, out owned);
        SavedReading live;
        SavedComponentExtrema liveComponent = null;
        string meshOnlyHash;
        try {
            var s = SelectSavedStudy(doc, studyName, config);
            studyName = s.Name;
            config = s.ConfigurationName;
            var opt = s.StaticStudyOptions;
            Require(!opt.LargeDisplacement2, "The selected study uses large displacement.");
            opt.ResultFolder = dir;
            Require(string.Equals(Path.GetFullPath(opt.ResultFolder).TrimEnd('\\'), dir.TrimEnd('\\'), StringComparison.OrdinalIgnoreCase), "Result folder mismatch.");
            SelectEquationSolver(s,requestedSolver);
            Write(Path.Combine(dir, "definition.json"), SavedDefinition(doc, s));
            var mesh = s.Mesh;
            // Read and submit lengths in the same explicit unit.
            const int metres = (int)swsLinearUnit_e.swsLinearUnitMeters;
            mesh.Unit = metres;
            Require(mesh.Unit == metres, "Cannot establish mesh length unit.");
            Require(Directory.GetFiles(dir, "*.cwr").Length == 0, "A CWR existed before remeshing.");
            var meshed = CreateRerunMesh(s, mesh, metres, scale, unmeshedGlobalSize, fallbackRatio, dir);
            var meshFiles = Directory.GetFiles(dir, "*.cwr");
            Require(meshFiles.Length <= 1, "Multiple CWR files after meshing.");
            meshOnlyHash = meshFiles.Length == 0 ? null : Hash(meshFiles[0]);
            Write(Path.Combine(dir, "mesh.json"), new { meshed.code, scale, meshed.size_m, meshed.tolerance_m,
                meshed.mesher, meshed.quality, controls = mesh.MeshControlCount, meshed.nodes, meshed.elements, meshed.failed,
                mesh_only_cwr_sha256 = meshOnlyHash });
            Check(meshed.code, "Create mesh");
            Require(!meshed.failed && meshed.nodes > 0 && meshed.elements > 0, "No valid mesh.");
            SelectEquationSolver(s,requestedSolver);
            int solverOption = s.StaticStudyOptions.SolverType;
            var started = DateTime.UtcNow;
            var solverCode = s.RunAnalysis();
            ArchiveSolverLogs(dir);
            var resultFiles = Directory.GetFiles(dir,"*.cwr");
            string listing = resultFiles.Length == 1 ? Path.Combine(dir,SolverListingPath(resultFiles[0])) : null;
            int? actualSolver = ActualListingSolver(listing);
            Write(Path.Combine(dir, "solver.json"), new { code = solverCode, started_utc = started.ToString("o"),
                finished_utc = DateTime.UtcNow.ToString("o"), sw_version = sw.RevisionNumber(), simulation_version = sim.VersionNumber,
                solver_option_before_analysis = solverOption, actual_listing_solver = actualSolver });
            Check(solverCode, "Run native study");
            Require(!requestedSolver.HasValue || actualSolver == requestedSolver, "Requested equation solver differs from the actual FISOL in the current OUT.");
            live = ReadSavedResults(s);
            Write(Path.Combine(dir, "live.json"), live);
            if (component != null) {
                Require(resultFiles.Length == 1, "Expected one live CWR for signed displacement readback.");
                string liveCwr = BoundStudyCwr(dir, copy, studyName, resultFiles[0]);
                liveComponent = ReadSavedComponent(s, component, liveCwr, Hash(liveCwr));
                Write(Path.Combine(dir, "displacement-component-live.json"), liveComponent);
            }
            int error = 0, warnings = 0;
            Require(doc.Save3(1, ref error, ref warnings) && error == 0, "Cannot save solved study: " + error);
        } finally { if (owned) sw.CloseDoc(doc.GetTitle()); }
        var files = Directory.GetFiles(dir, "*.cwr");
        Require(files.Length == 1 && new FileInfo(files[0]).Length > 0, "Expected one fresh CWR.");
        Require(meshOnlyHash == null || !SameDigest(meshOnlyHash, Hash(files[0])), "CWR still contains the mesh-stage bytes.");
        SavedReading reopened;
        doc = OpenPart(copy, true, out owned);
        try {
            var reopenedStudy = SelectSavedStudy(doc, studyName, config);
            string activeCwr = null;
            if (liveComponent != null) {
                activeCwr = BoundStudyCwr(reopenedStudy.StaticStudyOptions.ResultFolder, copy, studyName, files[0]);
                VerifyStudyCwr(activeCwr, files[0], liveComponent.cwr_sha256);
            }
            reopened = ReadSavedResults(reopenedStudy);
            Write(Path.Combine(dir, "reopened.json"), reopened);
            if (liveComponent != null) {
                var reopenedComponent = ReadSavedComponent(reopenedStudy, component, activeCwr, liveComponent.cwr_sha256);
                VerifyStudyCwr(activeCwr, files[0], liveComponent.cwr_sha256);
                Write(Path.Combine(dir, "displacement-component-reopened.json"), reopenedComponent);
                Require(SameMaximum(liveComponent.minimum, reopenedComponent.minimum) &&
                        SameMaximum(liveComponent.maximum, reopenedComponent.maximum),
                        "Signed displacement extrema differ after reopen.");
            }
        } finally { if (owned) sw.CloseDoc(doc.GetTitle()); }
        Require(live.nodes == reopened.nodes && live.elements == reopened.elements
            && SameMaximum(live.ures_max_mm, reopened.ures_max_mm) && SameMaximum(live.von_nodal_max_MPa, reopened.von_nodal_max_MPa), "Reopen readback differs.");
        Require(SameDigest(sourceHash, Hash(model)), "Source part changed during rerun.");
        bool? reactionMatch = SameSupportForces(live.support_reactions, reopened.support_reactions);
        Write(Path.Combine(dir, "rerun.json"), new { study = studyName, configuration = config, step = 1,
            component_frame = "model_global", source_sha256 = sourceHash, model = Path.GetFileName(copy), cwr = Path.GetFileName(files[0]),
            reopened, reopen_matched = true, support_reopen_matched = reactionMatch, mesh_convergence = "not_assessed_by_single_run" });
        var root = dir.TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
        var entries = Directory.EnumerateFiles(dir, "*", SearchOption.AllDirectories)
            .OrderBy(f => f, StringComparer.OrdinalIgnoreCase)
            .Select(f => new { path = f.Substring(root.Length).Replace('\\', '/'), length = new FileInfo(f).Length, sha256 = Hash(f) }).ToArray();
        if (liveComponent != null) {
            var sealedCwr = entries.Single(item => string.Equals(item.path, liveComponent.cwr, StringComparison.OrdinalIgnoreCase));
            Require(SameDigest(sealedCwr.sha256, liveComponent.cwr_sha256),
                    "The result database changed after the signed displacement readback.");
        }
        var manifest = Path.Combine(dir, "rerun-manifest.json");
        Write(manifest, new { schema = "saved-static-study/1", files = entries });
        Console.WriteLine(Json.Serialize(new { study = studyName, configuration = config, reopened, manifest, sha256 = Hash(manifest) }));
    }
}
