using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    const int ShellMetres = (int)swsLinearUnit_e.swsLinearUnitMeters;
    const int ShellMillimetres = (int)swsLinearUnit_e.swsLinearUnitMillimeters;

    static ICWStudy SelectShellArchiveStudy(IModelDoc2 doc, string studyName, string configuration) {
        var manager = sim.ActiveDoc.StudyManager;
        var indices = Enumerable.Range(0, manager.StudyCount).Where(index => {
            var study = manager.GetStudy(index);
            return study.Name == studyName && study.ConfigurationName == configuration && study.AnalysisType == 0 &&
                (study.MeshType == (int)swsMeshType_e.swsMeshTypeMidSurface || study.MeshType == (int)swsMeshType_e.swsMeshTypeSurfaces);
        }).ToArray();
        Require(indices.Length == 1, "Expected one named saved linear static shell study.");
        Require(doc.ConfigurationManager.ActiveConfiguration.Name == configuration || doc.ShowConfiguration2(configuration),
            "Cannot activate saved shell configuration " + configuration);
        manager = sim.ActiveDoc.StudyManager;
        manager.ActiveStudy = indices[0];
        var result = manager.GetStudy(manager.ActiveStudy);
        Require(result.Name == studyName && result.ConfigurationName == configuration &&
                doc.ConfigurationManager.ActiveConfiguration.Name == configuration, "Saved shell study identity differs.");
        return result;
    }

    static double[] ReadOptionalShellArray(Func<object> read, int length) {
        try {
            var value = read();
            var vector = value as IMathVector;
            var raw = (vector == null ? value : vector.ArrayData) as Array;
            if (raw == null || raw.Length != length) return null;
            var numbers = Numbers(raw);
            return numbers.All(Finite) ? numbers : null;
        } catch (COMException) {
            // These fields supplement the saved selections when the native read is available.
            return null;
        }
    }

    static double[][] ReferenceAxisPoints(IRefAxis axis) {
        var points = axis == null ? null : ReadOptionalShellArray(axis.GetRefAxisParams, 6);
        return points == null ? null : new[] { points.Take(3).ToArray(), points.Skip(3).ToArray() };
    }

    static object[] ReadModelReferenceAxes(IModelDoc2 doc) {
        try {
            var features = doc.FeatureManager.GetFeatures(false) as Array;
            if (features == null) return new object[0];
            return features.OfType<IFeature>()
                .Where(feature => feature.GetTypeName2() == "RefAxis" && !feature.IsSuppressed())
                .OrderBy(feature => feature.Name, StringComparer.Ordinal)
                .Select(feature => new {
                    feature = feature.Name,
                    axis_points_m = ReferenceAxisPoints(feature.GetSpecificFeature2() as IRefAxis)
                }).ToArray();
        } catch (COMException) {
            // The axes supplement CAD evidence. A read failure must not prevent a saved study from running.
            return null;
        }
    }

    static object DescribeShellSelection(IModelDoc2 doc, object item) {
        if (item == null) return null;
        if (item is IFace2) return DescribeSelection(doc, item);
        var vertex = item as IVertex;
        var edge = item as IEdge;
        var feature = item as IFeature;
        var persist = doc.Extension.GetPersistReference3(item) as byte[];
        if (vertex != null) return new { kind = "vertex", xyz_m = Numbers(vertex.GetPoint()), persist_ref = persist };
        if (edge != null) {
            var ends = new[]{edge.GetStartVertex() as IVertex, edge.GetEndVertex() as IVertex};
            var curve = edge.IGetCurve();
            var trim = edge.GetCurveParams3();
            var length = curve.GetLength3(trim.UMinValue, trim.UMaxValue);
            var circle = ReadOptionalShellArray(() => curve.IsCircle() ? curve.CircleParams : null, 7);
            return new { kind = "edge", ends_m = ends.Select(end => end == null ? null : Numbers(end.GetPoint())).ToArray(),
                length_m = length, persist_ref = persist,
                circle = circle != null && circle[6] > 0 ? new {
                    center_m = circle.Take(3).ToArray(), normal = circle.Skip(3).Take(3).ToArray(), radius_m = circle[6]
                } : null };
        }
        if (feature != null) {
            var specific = feature.GetSpecificFeature2();
            var plane = specific as IRefPlane;
            var transform = plane == null ? null : plane.Transform as IMathTransform;
            return new { kind = "feature", feature = feature.Name, feature_type = feature.GetTypeName2(), persist_ref = persist,
                plane_transform = transform == null ? null : Numbers(transform.ArrayData),
                axis_points_m = ReferenceAxisPoints(specific as IRefAxis) };
        }
        return new { kind = "other", persist_ref = persist };
    }

    static ICWShell SingleScenarioShell(ICWStudy study) {
        Require(study.ShellManager.ShellCount == 1, "A shell scenario requires one shell definition.");
        int code;
        var shell = study.ShellManager.GetShellAt(0,out code);
        Check(code,"Read scenario shell");
        Require(shell.State == 0,"The scenario shell is suppressed.");
        return shell;
    }

    static ICWLoadsAndRestraints[] ActiveScenarioBoundaries(ICWStudy study) {
        var manager = study.LoadsAndRestraintsManager;
        var active = new List<ICWLoadsAndRestraints>();
        for (int index = 0; index < manager.Count; index++) {
            int code;
            var entry = manager.GetLoadsAndRestraints(index,out code);
            Check(code,"Read scenario boundary");
            if (entry.State == 0) active.Add(entry);
        }
        return active.ToArray();
    }

    const int ScenarioPressureType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypePressure;
    const int ScenarioRestraintType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint;
    const int ScenarioPsi = (int)swsStrengthUnit_e.swsStrengthUnitPSI;

    static ICWStudy CreateArchivedShellScenario(IModelDoc2 doc, ICWStudy source, string name, Dictionary<string,object> scenario,
                                               out object sourcePressureReading) {
        Keys(scenario,"thickness_mm pressure_psi");
        double thickness = Number(scenario["thickness_mm"],"thickness_mm");
        double pressureValue = Number(scenario["pressure_psi"],"pressure_psi");
        Require(Finite(thickness) && thickness > 0 && Finite(pressureValue) && pressureValue > 0,
                "Scenario thickness and pressure must be positive.");
        var sourceShell = SingleScenarioShell(source);
        int middle = (int)swsShellOffsetOption_e.swsShellOffsetOption_Middle;
        var form = (swsShellFormulation_e)sourceShell.Formulation;
        Require(sourceShell.ShellOffsetOption == middle &&
                (form == swsShellFormulation_e.swsShellFormulationThin || form == swsShellFormulation_e.swsShellFormulationThick),
                "Scenario source must have a centered isotropic thin or thick shell.");
        var shellFaces = Enumerable.Range(0,sourceShell.EntityCount).Select(sourceShell.GetEntityAt).ToArray();
        var material = sourceShell.GetShellMaterial();
        Require(shellFaces.Length > 0 && shellFaces.All(face => face is IFace2) && material != null &&
                source.ContactManager.ContactSetCount == 0,"Shell faces, material or contacts are unsupported for this scenario.");
        var boundaries = ActiveScenarioBoundaries(source);
        var restraints = boundaries.Where(load => load.Type == ScenarioRestraintType).ToArray();
        var pressures = boundaries.Where(load => load.Type == ScenarioPressureType).ToArray();
        Require(restraints.Length > 0 && pressures.Length == 1 && boundaries.Length == restraints.Length + 1,
                "Scenario source must have restraints and a single active pressure.");
        int selectionType;
        var reference = pressures[0].GetReferenceGeometry(out selectionType);
        var pressureFaces = new List<object>();
        for (int index = 0; index < pressures[0].EntityCount; index++) {
            int type;
            var face = pressures[0].GetEntityAt(index,out type);
            if (face == null && type == 0 && reference != null && index == pressures[0].EntityCount - 1) continue;
            Require(face is IFace2,"Expected a scenario pressure selected face.");
            pressureFaces.Add(face);
        }
        int sourceCloseCode;
        var sourcePressure = ReadSavedPressure(doc,(ICWPressure)pressures[0],out sourceCloseCode);
        int normal = (int)swsPressureType_e.swsPressureTypeNormal;
        int referenced = (int)swsPressureType_e.swsPressureTypeUseReferenceGeometry;
        Require(pressureFaces.Count > 0 && !sourcePressure.nonuniform && Finite(sourcePressure.value) && sourcePressure.value != 0 &&
                (sourcePressure.pressure_type_code == normal ||
                (sourcePressure.pressure_type_code == referenced && reference != null && sourcePressure.direction_type.HasValue)),
                "Expected a saved uniform pressure on shell faces with a readable direction.");
        sourcePressureReading = new { parameters = sourcePressure, close_code = sourceCloseCode };

        // The legacy design study can restore linked values when closing a copied study.
        // Create independent shell and pressure features while copying the source restraints.
        var manager = sim.ActiveDoc.StudyManager;
        int code;
        var target = manager.CreateNewStudy3(name,0,0,out code);
        Check(code,"Create independent shell scenario study");
        Require(target != null && target.ConfigurationName == source.ConfigurationName,"Scenario study configuration differs.");
        var sourceOptions = source.StaticStudyOptions;
        var targetOptions = target.StaticStudyOptions;
        targetOptions.LargeDisplacement2 = sourceOptions.LargeDisplacement2;
        targetOptions.UseInertialRelief2 = sourceOptions.UseInertialRelief2;
        targetOptions.UseSoftSpring2 = sourceOptions.UseSoftSpring2;
        target.Mesh.Quality = source.Mesh.Quality;
        target.Mesh.MesherType = source.Mesh.MesherType;
        if (target.ShellManager.ShellCount == 0)
            Check(target.ShellManager.CreateShell(shellFaces),"Bind scenario shell to the source faces");
        var shell = SingleScenarioShell(target);
        var boundFaces = Enumerable.Range(0,shell.EntityCount).Select(shell.GetEntityAt).ToArray();
        Require(boundFaces.Length == shellFaces.Length &&
                shellFaces.All(face => boundFaces.Count(bound => sw.IsSame(face,bound) == 1) == 1),
                "Scenario shell face selections differ from the source.");
        shell.ShellBeginEdit();
        try {
            shell.ShellUnit = ShellMillimetres;
            shell.ShellThickness = thickness;
            shell.Formulation = (int)form;
            shell.ShellOffsetOption = middle;
        } finally {
            Check(shell.ShellEndEdit(),"Save independent shell thickness and formulation");
        }
        Check(shell.SetShellMaterial(material),"Assign source shell material to scenario");
        var activeSource = SelectShellArchiveStudy(doc,source.Name,source.ConfigurationName);
        var restraintNames = restraints.Select(load => (object)load.Name).ToArray();
        Check(activeSource.LoadsAndRestraintsManager.CopyLoadsAndRestraintsToStudy(name,restraintNames),
              "Copy scenario restraints from the source study");
        var activeTarget = SelectShellArchiveStudy(doc,name,source.ConfigurationName);
        bool useReference = sourcePressure.pressure_type_code == referenced;
        var pressure = activeTarget.LoadsAndRestraintsManager.AddPressure(sourcePressure.pressure_type_code,pressureFaces.ToArray(),
            useReference ? reference : null,out code);
        Check(code,"Add independent shell pressure");
        pressure.PressureBeginEdit();
        try {
            pressure.Unit = ScenarioPsi;
            pressure.Value = sourcePressure.value < 0 ? -pressureValue : pressureValue;
            if (useReference) pressure.DirectionType = sourcePressure.direction_type.Value;
            pressure.ReverseDirection2 = sourcePressure.reverse_direction;
        } finally {
            Check(pressure.PressureEndEdit(),"Save independent scenario pressure");
        }
        Require(activeTarget.MeshType == source.MeshType && activeTarget.ContactManager.ContactSetCount == 0,
                "The independent scenario mesh or contact settings differ.");
        return activeTarget;
    }

    static object ReadArchivedShellScenario(IModelDoc2 doc, ICWStudy study, Dictionary<string,object> scenario) {
        var shell = SingleScenarioShell(study);
        double thicknessMm = Number(scenario["thickness_mm"],"thickness_mm");
        int thicknessUnit = shell.ShellUnit;
        double rawThickness = shell.ShellThickness;
        double thicknessReadMm = thicknessUnit == ShellMillimetres ? rawThickness
            : thicknessUnit == (int)swsLinearUnit_e.swsLinearUnitInches ? rawThickness * 25.4
            : thicknessUnit == ShellMetres ? rawThickness * 1000.0 : double.NaN;
        Require(Finite(thicknessReadMm) && Close(thicknessReadMm,thicknessMm),
                string.Format(CultureInfo.InvariantCulture,
                    "Scenario shell thickness differs on readback: requested {0:G17} mm, returned {1:G17} in unit {2}.",
                    thicknessMm,rawThickness,thicknessUnit));

        var pressures = ActiveScenarioBoundaries(study).Where(load => load.Type == ScenarioPressureType).ToArray();
        Require(pressures.Length == 1,"The scenario pressure is missing or duplicated.");
        var saved = ReadSavedPressure(doc,(ICWPressure)pressures[0]);
        Require(saved.unit_code == ScenarioPsi && !saved.nonuniform &&
                Close(Math.Abs(saved.value),Number(scenario["pressure_psi"],"pressure_psi")),"Scenario pressure differs on readback.");
        return new { thickness_mm = thicknessReadMm, thickness_raw = rawThickness, thickness_unit = thicknessUnit,
            pressure_psi = Math.Abs(saved.value), pressure_psi_signed = saved.value, pressure_reverse_direction = saved.reverse_direction };
    }

    static object ReadArchivedShellDefinition(IModelDoc2 doc, ICWStudy study) {
        var shells = study.ShellManager;
        var definitions = new List<object>();
        var properties = new[]{"EX", "NUXY", "DENS", "ALPX"};
        for (int i = 0; i < shells.ShellCount; i++) {
            int code;
            var shell = shells.GetShellAt(i, out code);
            Check(code, "Read archived shell definitions");
            var material = shell.GetShellMaterial();
            var entities = Enumerable.Range(0, shell.EntityCount)
                .Select(index => DescribeShellSelection(doc, shell.GetEntityAt(index))).ToArray();
            var values = new Dictionary<string, object>();
            if (material != null) {
                foreach (var property in properties) {
                    bool curve;
                    double value = material.GetPropertyByName2(0, property, out curve);
                    values[property] = new { value, temperature_curve = curve };
                }
            }
            definitions.Add(new { shell.Name, shell.State, shell.Formulation, thickness = shell.ShellThickness,
                unit_code = shell.ShellUnit, offset_type = shell.ShellOffsetOption, offset = shell.ShellOffsetValue, entities,
                material = material == null ? null : material.MaterialName, properties_SI = values });
        }
        var manager = study.LoadsAndRestraintsManager;
        var boundaries = new List<object>();
        bool hasPrescribedTemperature = false;
        for (int i = 0; i < manager.Count; i++) {
            int code;
            var entry = manager.GetLoadsAndRestraints(i, out code);
            Check(code, "Read archived shell boundary");
            hasPrescribedTemperature |= entry.State == 0 && entry.Type == PrescribedTemperatureType;
            var selected = new List<object>();
            for (int index = 0; index < entry.EntityCount; index++) {
                int type;
                var entity = entry.GetEntityAt(index, out type);
                selected.Add(new { type_code = type, entity = DescribeShellSelection(doc, entity) });
            }
            object reference = null, parameters = null;
            double[] direction = null;
            string error = null;
            try {
                int type;
                var referenceEntity = entry.GetReferenceGeometry(out type);
                reference = DescribeShellSelection(doc, referenceEntity);
                parameters = SavedBoundaryParameters(doc, entry);
                var feature = referenceEntity as IFeature;
                if (entry.State == 0 && entry.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce &&
                    feature != null && feature.GetTypeName2() == "RefAxis")
                    direction = ReadOptionalShellArray(entry.GetDirection, 3);
            } catch (Exception ex) { error = ex.Message; }
            boundaries.Add(new { entry.Name, type_code = entry.Type, state = entry.State, selected, reference, parameters,
                direction_raw = direction, detail_error = error });
        }
        var options = study.StaticStudyOptions;
        object zeroStrainTemperature = null;
        string zeroStrainTemperatureError = null;
        if (hasPrescribedTemperature) {
            try { zeroStrainTemperature = ReadSavedZeroStrainTemperature(options); }
            catch (COMException error) { zeroStrainTemperatureError = error.Message; }
            catch (InvalidDataException error) { zeroStrainTemperatureError = error.Message; }
        }
        return new { study = study.Name, configuration = study.ConfigurationName, mesh_type = study.MeshType,
            analysis_type = study.AnalysisType, step = 1, large_displacement = options.LargeDisplacement2,
            inertial_relief = options.UseInertialRelief2, soft_springs = options.UseSoftSpring2,
            reference_axes = ReadModelReferenceAxes(doc),
            zero_strain_temperature = zeroStrainTemperature, zero_strain_temperature_error = zeroStrainTemperatureError,
            shells = definitions, boundaries, contact_sets = study.ContactManager.ContactSetCount,
            component_contacts = study.ContactManager.ContactComponentCount };
    }

    static string[] ArchiveShellStressComponents(Dictionary<string,object> request) {
        var values = Field(request, "shell_stress_components") as Array;
        Require(values != null, "shell_stress_components must be a JSON array.");
        var names = values.Cast<object>().Select(value => value as string).ToArray();
        var valid = new[]{"SX","SY","SZ","TXY","TXZ","TYZ","P1","P2","P3","VON"};
        Require(names.All(valid.Contains) && names.Distinct().Count() == names.Length, "Unsupported or duplicate shell stress component.");
        return names.Concat(new[]{"VON"}).Distinct().ToArray();
    }

    static IFace2[] ArchiveShellFaces(IModelDoc2 doc, ICWStudy study) {
        var manager = study.ShellManager;
        var faces = new List<IFace2>();
        for (int i = 0; i < manager.ShellCount; i++) {
            int code;
            var shell = manager.GetShellAt(i, out code);
            Check(code, "Get shell faces");
            if (shell.State != 0) continue;
            for (int index = 0; index < shell.EntityCount; index++) {
                var face = shell.GetEntityAt(index) as IFace2;
                if (face != null && !faces.Any(present => sw.IsSame(present, face) == 1)) faces.Add(face);
            }
        }
        if (faces.Count == 0) {
            var sheets = ((IPartDoc)doc).GetBodies2((int)SolidWorks.Interop.swconst.swBodyType_e.swSheetBody, true) as Array;
            if (sheets != null) faces.AddRange(sheets.Cast<IBody2>().SelectMany(Faces));
        }
        if (faces.Count == 0) faces.AddRange(Bodies(doc).SelectMany(Faces));
        Require(faces.Count > 0, "No selectable faces for archived shell stress.");
        return faces.ToArray();
    }

    static string ArchiveShellCsv(string directory, string filename, string header, IEnumerable<double[]> rows) {
        var output = Path.Combine(directory, filename);
        using (var file = new StreamWriter(output, false, new UTF8Encoding(false))) {
            file.WriteLine(header);
            foreach (var row in rows) file.WriteLine(string.Join(",", row.Select(n => n.ToString("R", CultureInfo.InvariantCulture))));
        }
        return Hash(output);
    }

    static double[][] ArchiveShellRows(object raw, int width) {
        var values = Numbers(raw);
        Require(values.Length >= width && values.Length % width == 0 && values.All(Finite), "Unexpected native shell table.");
        var rows = new double[values.Length / width][];
        for (int i = 0; i < rows.Length; i++) {
            rows[i] = new double[width];
            Array.Copy(values, i*width, rows[i], 0, width);
        }
        return rows.OrderBy(row => PositiveMeshIndex(row[0])).ThenBy(row => row[1]).ToArray();
    }

    static Dictionary<string,string> ReadArchiveShellTables(IModelDoc2 doc, ICWStudy study, string directory,
                                                            string[] components, out SavedReading metrics) {
        Directory.CreateDirectory(directory);
        var results = study.Results;
        Require(results != null, "Saved shell results are unavailable.");
        var mesh = study.Mesh;
        var tabs = new Dictionary<string,string>(StringComparer.Ordinal);
        int code;
        var nodes = ArchiveShellRows(mesh.GetNodes(), 4);
        Require(nodes.Length == mesh.NodeCount && nodes.Select(row => row[0]).Distinct().Count() == nodes.Length,
                "Shell mesh node inventory differs.");
        var positions = nodes.ToDictionary(row => (int)row[0], row => row.Skip(1).ToArray());
        tabs["nodes.csv"] = ArchiveShellCsv(directory,"nodes.csv","id,x_m,y_m,z_m",nodes);
        var rawElements = Numbers(mesh.GetElements());
        const int stride = 16;
        int nodeSlots = mesh.Quality == (int)swsMeshQuality_e.swsMeshQualityHigh ? 6 : 3;
        Require(mesh.ElementCount > 0 && rawElements.Length == stride*mesh.ElementCount, "Shell element table does not match native count.");
        var connectivity = ArchiveShellRows(rawElements,stride).Select(row => row.Take(nodeSlots+1).ToArray()).ToArray();
        Require(connectivity.Select(row => row[0]).Distinct().Count() == mesh.ElementCount &&
                connectivity.All(row => row.Skip(1).Select(PositiveMeshIndex).Distinct().Count() == nodeSlots &&
                    row.Skip(1).All(n => positions.ContainsKey(PositiveMeshIndex(n)))), "Shell triangle connectivity references invalid nodes.");
        // GetElements also includes quality diagnostics that can be recomputed when a CWR is reopened.
        var header = "id," + string.Join(",", Enumerable.Range(1,nodeSlots).Select(i => "n" + i));
        tabs["elements.csv"] = ArchiveShellCsv(directory,"elements.csv",header,connectivity);

        var translationRaw = results.GetTranslationalDisplacement(1,null,ShellMillimetres,out code);
        Check(code,"Read archived shell translations");
        var displacements = ArchiveShellRows(translationRaw, 5);
        Require(displacements.Length == nodes.Length && displacements.Select(row => row[0]).SequenceEqual(nodes.Select(row => row[0])),
                "Shell displacement table does not cover the native nodes.");
        tabs["translations.csv"] = ArchiveShellCsv(directory,"translations.csv","id,ux_mm,uy_mm,uz_mm,ures_mm",displacements);

        var rotationRaw = results.GetRotationalDisplacement(1, null,
            (int)swsResultsRotationalDisplacementUnit_e.swsResultsRotationalDisplacementUnitRad, out code);
        if (code == 0 && rotationRaw is Array) {
            int width = ((Array)rotationRaw).Length / nodes.Length;
            Require(width == 4 || width == 5,"Unexpected shell rotation record width.");
            var rotations = ArchiveShellRows(rotationRaw,width);
            Require(rotations.Length == nodes.Length && rotations.Select(row => row[0]).SequenceEqual(nodes.Select(row => row[0])),
                "Shell rotation table does not cover the native nodes.");
            tabs["rotations.csv"] = ArchiveShellCsv(directory,"rotations.csv","id,rx_rad,ry_rad,rz_rad" + (width==5 ? ",rres_rad" : ""),rotations);
        }
        var reactionsRaw = results.GetReactionForcesAndMoments(1,null,0,out code);
        Check(code,"Read archived shell reactions");
        var reactions = ArchiveShellRows(reactionsRaw, 9);
        Require(reactions.Select(row => row[0]).Distinct().Count() == reactions.Length &&
                reactions.All(row => positions.ContainsKey((int)row[0])), "Unexpected native shell reaction node inventory.");
        tabs["reactions.csv"] = ArchiveShellCsv(directory,"reactions.csv","id,fx_N,fy_N,fz_N,fres_N,mx_Nm,my_Nm,mz_Nm,mres_Nm",reactions);

        var faces = ArchiveShellFaces(doc,study).Cast<object>().ToArray();
        SavedMaximum peak = null;
        foreach (var side in new[]{swsShellFace_e.swsShellFace_Top,swsShellFace_e.swsShellFace_Bottom}) {
            var sideName = side == swsShellFace_e.swsShellFace_Top ? "top" : "bottom";
            foreach (var component in components) {
                var kind = (swsStressComponent_e)Enum.Parse(typeof(swsStressComponent_e), "swsStressComponent"+component);
                var values = results.GetStressForEntities3(true,(int)kind,1,null,faces,
                    (int)swsStrengthUnit_e.swsStrengthUnitNewtonPerSquareMillimeter,(int)side,0,false,out code);
                Check(code,"Read archived shell " + sideName + " " + component);
                var pairs = ArchiveShellRows(values,2);
                Require(pairs.All(row => positions.ContainsKey((int)row[0])), "Shell stress carries an unknown node ID.");
                var name = "stress-"+sideName+"-"+component+".csv";
                tabs[name] = ArchiveShellCsv(directory,name,"id,stress_MPa",pairs);
                if (component == "VON") {
                    var chosen = pairs.OrderByDescending(row => row[1]).First();
                    var node = (int)chosen[0];
                    if (peak == null || chosen[1] > peak.value)
                        peak = new SavedMaximum {node=node,value=chosen[1],xyz_m=positions[node]};
                }
            }
        }
        Require(peak != null, "Missing two-sided von Mises peak.");
        var uRaw = results.GetMinMaxDisplacement((int)swsDisplacementComponent_e.swsDisplacementComponentURES,1,null,ShellMillimetres,out code);
        var u = Maximum(mesh,uRaw,code);
        double peakFromTable = displacements.Max(row => row[4]);
        Require(Math.Abs(peakFromTable-u.value) <= 1e-7 + 1e-6*Math.Abs(u.value), "Shell displacement peak differs between native channels.");
        metrics = new SavedReading {nodes=mesh.NodeCount,elements=mesh.ElementCount,ures_max_mm=u,von_nodal_max_MPa=peak};
        return tabs;
    }

    static SavedMeshAttempt RemeshArchivedShell(ICWStudy study, Dictionary<string,object> request, double scale, string dir) {
        var mesh = study.Mesh;
        mesh.Unit = ShellMetres;
        Require(mesh.Unit == ShellMetres,"Cannot set shell mesh length units.");
        double size = mesh.ElementSize;
        double tolerance = mesh.Tolerance;
        bool nominal = request.ContainsKey("nominal_mesh_mm");
        if (!Finite(size) || size <= 0 || !Finite(tolerance) || tolerance <= 0)
            mesh.GetDefaultElementSizeAndTolerance(ShellMetres,out size,out tolerance);
        if (nominal) {
            var requested = Number(request["nominal_mesh_mm"], "nominal_mesh_mm")/1000.0;
            Require(Finite(requested) && requested > 0,"Invalid nominal shell element size.");
            tolerance = Finite(size) && size > 0 && Finite(tolerance) && tolerance > 0 ? requested*(tolerance/size) : requested*0.05;
            size = requested;
        }
        if (mesh.MesherType != (int)swsMesherType_e.swsMesherTypeStandard) {
            double maximum = mesh.MaxElementSize, minimum = mesh.MinElementSize;
            if (!(maximum > 0 && minimum > 0 && maximum >= minimum))
                mesh.GetDefaultMaxAndMinElementSize(ShellMetres, out maximum, out minimum);
            if (nominal) {
                minimum = maximum > 0 && minimum > 0 ? size*(minimum/maximum) : size*0.25;
                maximum = size;
            }
            size = maximum;
            tolerance = minimum;
        }
        Require(Finite(size) && size > 0 && Finite(tolerance) && tolerance > 0 && tolerance <= size, "No usable shell mesh lengths.");
        var prior = new {stored_global_m=mesh.ElementSize,stored_tolerance_m=mesh.Tolerance,
            stored_min_m=mesh.MinElementSize,stored_max_m=mesh.MaxElementSize,nominal,scale,mesh.Quality,mesh.MesherType};
        var result = CreateSavedMesh(study,mesh,ShellMetres,size*scale,tolerance*scale,true);
        Write(Path.Combine(dir,"mesh-basis.json"),prior);
        return result;
    }

    static void DiagnoseShellStudyByName(string model, string name, string configuration,
                                         SavedMeshAttempt mesh, string directory) {
        Directory.CreateDirectory(directory);
        string copy = Path.Combine(directory,"probe.sldprt");
        string cwr = Path.Combine(directory,"probe-" + name + ".CWR");
        var record = new Dictionary<string,object> {
            {"schema","saved-shell-named-study-diagnostic/1"}, {"method","RunSpecifiedStudyByName"},
            {"study",name}, {"configuration",configuration}, {"source_model_sha256",Hash(model)}
        };
        try {
            File.Copy(model,copy);
            File.SetAttributes(copy,FileAttributes.Normal);
            bool owned;
            var doc = OpenPart(copy,false,out owned);
            try {
                Require(owned,"Expected a fresh named-study diagnostic copy.");
                var study = SelectShellArchiveStudy(doc,name,configuration);
                var options = study.StaticStudyOptions;
                options.ResultFolder = directory;
                Require(string.Equals(Path.GetFullPath(options.ResultFolder).TrimEnd('\\'),directory.TrimEnd('\\'),
                    StringComparison.OrdinalIgnoreCase),"Named-study diagnostic result folder differs.");
                var remesh = CreateSavedMesh(study,study.Mesh,ShellMetres,mesh.size_m,mesh.tolerance_m,true);
                record["mesh"] = new {remesh.code,remesh.nodes,remesh.elements,remesh.quality,remesh.size_m,remesh.tolerance_m};
                Check(remesh.code,"Create named-study diagnostic mesh");
                Require(remesh.nodes > 0 && remesh.elements > 0 && !remesh.failed,"No named-study diagnostic mesh.");
                record["mesh_cwr_sha256"] = Hash(cwr);

                doc.SetSaveFlag();
                int errors = 0, warnings = 0;
                Require(doc.Save3(1,ref errors,ref warnings) && errors == 0,"Cannot save named-study diagnostic copy.");
                var manager = sim.ActiveDoc.StudyManager;
                var selection = manager.RunSpecifiedStudyOptions;
                for (int i = 0; i < manager.StudyCount; i++) {
                    int removed = selection.RemoveStudy(manager.GetStudy(i).Name);
                    Require(removed == 0 || removed == (int)swsRunStudiesRunMeshOptionErrorCode_e.swsRunStudiesRunMeshOptionErrorCode_StudyIsNotAdded,
                        "Cannot clear a named-study run option: " + removed);
                }
                int added = selection.AddStudyOption(name,(int)swsRunStudiesRunMeshOptions_e.swsRunStudiesRunMeshOptions_MeshAndRun);
                record["add_option_code"] = added;
                Check(added,"Select named diagnostic study");

                record["started_utc"] = DateTime.UtcNow.ToString("o");
                int code;
                var result = manager.RunSpecifiedStudyByName(out code);
                record["finished_utc"] = DateTime.UtcNow.ToString("o");
                record["batch_code"] = code;
                record["batch_code_label"] = ((swsRunStudiesErrorCode_e)code).ToString();
                if (result != null) {
                    string itemName;
                    int itemStatus;
                    int itemCode = result.GetFirstItem(out itemName,out itemStatus);
                    record["item_code"] = itemCode;
                    record["item_study"] = itemName;
                    if (itemCode == 0) {
                        string unexpectedName;
                        int unexpectedStatus;
                        int endCode = result.GetNextItem(out unexpectedName,out unexpectedStatus);
                        record["next_item_code"] = endCode;
                        record["item_status"] = itemStatus;
                        record["item_status_label"] = ((swsRunStudiesStatusCode_e)itemStatus).ToString();
                        record["item_matched"] = string.Equals(itemName,name,StringComparison.Ordinal) &&
                            endCode == (int)swsRunStudiesResultsErrorCode_e.swsRunStudiesResultsErrorCode_ReachedEndOfResults;
                    }
                }
                record["live_results_present"] = study.Results != null;
                doc.SetSaveFlag();
                errors = warnings = 0;
                Require(doc.Save3(1,ref errors,ref warnings) && errors == 0,"Cannot save named-study diagnostic state.");
            } finally { if (owned) sw.CloseDoc(doc.GetTitle()); }
            ArchiveSolverLogs(directory);
        } catch(Exception error) {
            record["error"] = error.ToString();
        }
        record["messages"] = Directory.GetFiles(directory,"*.MSG")
            .Select(path=>new {path=Path.GetFileName(path),bytes=new FileInfo(path).Length,sha256=Hash(path)}).ToArray();
        if (File.Exists(copy)) record["model"] = new {path=Path.GetFileName(copy),sha256=Hash(copy)};
        if (File.Exists(cwr)) record["cwr"] = new {path=Path.GetFileName(cwr),sha256=Hash(cwr)};
        Write(Path.Combine(directory,"diagnostic.json"),record);
    }

    static void RerunShellArchive(string requestPath, string directory) {
        var frozen = Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request = ReadObject(frozen);
        Keys(request,"model model_sha256 study configuration shell_stress_components","mesh_scale nominal_mesh_mm scenario");
        var scenario = request.ContainsKey("scenario") ? ObjectAt(request["scenario"],"scenario") : null;
        var components = ArchiveShellStressComponents(request);
        string source = TextField(request,"model");
        string sourceHash = TextField(request,"model_sha256");
        string sourceStudy = TextField(request,"study"), configuration = TextField(request,"configuration");
        string name = scenario == null ? sourceStudy : sourceStudy + " - Scenario";
        double scale = request.ContainsKey("mesh_scale") ? Number(request["mesh_scale"],"mesh_scale") : 1.0;
        Require(Path.IsPathRooted(source) && Path.GetExtension(source).Equals(".sldprt",StringComparison.OrdinalIgnoreCase) &&
                SameDigest(Hash(source),sourceHash) && Finite(scale) && scale > 0, "Approved shell input or mesh scale differs.");
        string copy = Path.Combine(directory,"shell_" + Guid.NewGuid().ToString("N").Substring(0,10) + ".sldprt");
        File.Copy(source,copy);
        File.SetAttributes(copy,FileAttributes.Normal);
        Require(SameDigest(Hash(copy),sourceHash),"Approved shell copy fingerprint differs.");
        bool owned;
        string meshOnlyHash, cwr;
        bool meshOnly;
        SavedMeshAttempt remesh;
        SavedReading live = null, reopened = null;
        Dictionary<string,string> liveTables = null, reopenedTables = null;
        var document = OpenPart(copy,false,out owned);
        try {
            Require(owned,"Expected a newly opened shell working copy.");
            var study = SelectShellArchiveStudy(document,sourceStudy,configuration);
            if (scenario != null) {
                Write(Path.Combine(directory,"definition-original.json"),ReadArchivedShellDefinition(document,study));
                object sourcePressure;
                study = CreateArchivedShellScenario(document,study,name,scenario,out sourcePressure);
                Write(Path.Combine(directory,"scenario-source-pressure.json"),sourcePressure);
            }
            var options = study.StaticStudyOptions;
            Require(!options.LargeDisplacement2,"Saved shell uses large displacement.");
            options.ResultFolder = directory;
            Require(string.Equals(Path.GetFullPath(options.ResultFolder).TrimEnd('\\'),directory.TrimEnd('\\'),StringComparison.OrdinalIgnoreCase),
                    "Shell result location differs.");
            if (scenario != null)
                Write(Path.Combine(directory,"scenario.json"),ReadArchivedShellScenario(document,study,scenario));
            Write(Path.Combine(directory,"definition.json"),ReadArchivedShellDefinition(document,study));
            remesh = RemeshArchivedShell(study,request,scale,directory);
            var meshFiles = Directory.GetFiles(directory,"*.cwr");
            Require(meshFiles.Length <= 1,"More than one shell mesh CWR.");
            meshOnlyHash = meshFiles.Length == 1 ? Hash(meshFiles[0]) : null;
            Write(Path.Combine(directory,"mesh.json"),new {remesh.code,scale,remesh.size_m,remesh.tolerance_m,remesh.mesher,
                remesh.quality,remesh.nodes,remesh.elements,remesh.failed,mesh_only_cwr_sha256=meshOnlyHash});
            Check(remesh.code,"Create archived shell mesh");
            Require(remesh.nodes > 0 && remesh.elements > 0 && !remesh.failed,"No valid shell mesh.");
            var started = DateTime.UtcNow;
            int status = study.RunAnalysis();
            ArchiveSolverLogs(directory);
            Write(Path.Combine(directory,"solver.json"),new {code=status,started_utc=started.ToString("o"),
                finished_utc=DateTime.UtcNow.ToString("o"),sw_version=sw.RevisionNumber(),simulation_version=sim.VersionNumber});
            Check(status,"Solve archived shell study");
            cwr = BoundStudyCwr(options.ResultFolder,copy,name,Directory.GetFiles(directory,"*.cwr").Single());
            meshOnly = meshOnlyHash != null && study.Results == null && SameDigest(Hash(cwr),meshOnlyHash);
            if (!meshOnly) {
                liveTables = ReadArchiveShellTables(document,study,Path.Combine(directory,"live-fields"),components,out live);
                Write(Path.Combine(directory,"live.json"),live);
            }
            int err = 0, warnings = 0;
            if (scenario != null || meshOnly) document.SetSaveFlag();
            Require(document.Save3(1,ref err,ref warnings) && err == 0,"Cannot save shell study working copy.");
            if (scenario != null)
                Write(Path.Combine(directory,"scenario-saved.json"),ReadArchivedShellScenario(document,study,scenario));
        } finally { if (owned) sw.CloseDoc(document.GetTitle()); }
        var cwrHash = Hash(cwr);
        Require(new FileInfo(cwr).Length > 0, "Empty shell CWR.");
        Require(meshOnly == SameDigest(meshOnlyHash,cwrHash), "Saved CWR digest is inconsistent with the observed shell result state.");
        var modelHash = Hash(copy);
        NativeTriangleTables meshTables = null;
        document = OpenPart(copy,true,out owned);
        try {
            Require(owned,"Expected a reopened shell working copy.");
            var study = SelectShellArchiveStudy(document,name,configuration);
            var active = BoundStudyCwr(study.StaticStudyOptions.ResultFolder,copy,name,cwr);
            VerifyStudyCwr(active,cwr,cwrHash);
            if (scenario != null) {
                Write(Path.Combine(directory,"scenario-reopened.json"),ReadArchivedShellScenario(document,study,scenario));
                Write(Path.Combine(directory,"definition-reopened.json"),ReadArchivedShellDefinition(document,study));
            }
            if (meshOnly) {
                Require(string.Equals(active,cwr,StringComparison.OrdinalIgnoreCase) && study.Results == null,
                    "Reopened shell study differs from the observed mesh-only binding.");
                meshTables = ExportNativeTriangleTables(study.Mesh,Path.Combine(directory,"mesh-reopened"));
                Require(meshTables.nodes == remesh.nodes && meshTables.elements == remesh.elements,
                    "Reopened shell mesh counts differ from the remesh.");
            } else {
                reopenedTables = ReadArchiveShellTables(document,study,Path.Combine(directory,"reopened-fields"),components,out reopened);
                Write(Path.Combine(directory,"reopened.json"),reopened);
            }
        } finally { if (owned) sw.CloseDoc(document.GetTitle()); }
        Require(SameDigest(Hash(cwr),cwrHash) && SameDigest(Hash(copy),modelHash) && SameDigest(Hash(source),sourceHash),
                "Shell source, CWR or saved model changed during reopening.");
        if (meshOnly) {
            Write(Path.Combine(directory,"shell-mesh-only.json"),new {schema="saved-shell-mesh-only/1",study=name,
                source_study=sourceStudy,configuration,source_sha256=sourceHash,model=Path.GetFileName(copy),model_sha256=modelHash,
                cwr=Path.GetFileName(cwr),cwr_sha256=cwrHash,mesh_stage_cwr_sha256=meshOnlyHash,run_analysis_code=0,
                live_results_present=false,reopened_results_present=false,mesh_directory="mesh-reopened",mesh=meshTables});
            DiagnoseShellStudyByName(copy,name,configuration,remesh,Path.Combine(directory,"named-study"));
            Require(SameDigest(Hash(cwr),cwrHash) && SameDigest(Hash(copy),modelHash) && SameDigest(Hash(source),sourceHash),
                "Named-study diagnostics changed the verified mesh-only pair or source.");
            throw new InvalidDataException("No native shell results. See shell-mesh-only.json and named-study/diagnostic.json.");
        }
        Require(SameJson(Json.DeserializeObject(Json.Serialize(live)),Json.DeserializeObject(Json.Serialize(reopened))) &&
                liveTables.Count == reopenedTables.Count && liveTables.All(row => reopenedTables.ContainsKey(row.Key) &&
                    SameDigest(row.Value,reopenedTables[row.Key])), "Archived shell fields or metrics differ on reopen.");
        var identicalSignedStress = IdenticalSignedShellStressComponents(components, nameOnDisk => reopenedTables[nameOnDisk]);
        Write(Path.Combine(directory,"shell-fields.json"),new {schema="saved-shell-field-tables/1",study=name,
            configuration,step=1,components,rotation_unit=reopenedTables.ContainsKey("rotations.csv") ? "rad" : null,
            identical_signed_stress_components=identicalSignedStress,
            live=liveTables,reopened=reopenedTables,cwr_sha256=cwrHash,model_sha256=modelHash});
        Write(Path.Combine(directory,"rerun.json"),new {study=name,source_study=sourceStudy,configuration,step=1,component_frame="model_global",
            source_sha256=sourceHash,model=Path.GetFileName(copy),cwr=Path.GetFileName(cwr),reopened,
            reopen_matched=true,support_reopen_matched=(bool?)null});
        var root = directory.TrimEnd(Path.DirectorySeparatorChar)+Path.DirectorySeparatorChar;
        var entries = Directory.EnumerateFiles(directory,"*",SearchOption.AllDirectories).OrderBy(p => p,StringComparer.OrdinalIgnoreCase)
            .Select(file => new {path=file.Substring(root.Length).Replace('\\','/'),length=new FileInfo(file).Length,sha256=Hash(file)}).ToArray();
        var manifest = Path.Combine(directory,"rerun-manifest.json");
        Write(manifest,new {schema="saved-static-study/1",files=entries});
        Console.WriteLine(Json.Serialize(new {study=name,configuration,reopened,manifest,sha256=Hash(manifest)}));
    }
}
