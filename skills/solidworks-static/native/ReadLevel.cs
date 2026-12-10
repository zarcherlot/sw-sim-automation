using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    // Bind a recorded API return to the fingerprint of the database observed at that stage.
    static Dictionary<string,object> ReadNonlinearStage(Dictionary<string,object> pin, string cwr,
                                                         string digest, int code, string stage) {
        Keys(pin, "path sha256");
        string recordPath = TextField(pin, "path");
        Require(Path.IsPathRooted(recordPath), stage + " record requires an absolute path.");
        var record = ReadPinned(recordPath, TextField(pin, "sha256"));
        Require(Number(Field(record, "code"), "code") == code, stage + " must record return code " + code + ".");
        var files = Field(record, "cwr") as object[];
        Require(files != null, stage + " requires a CWR inventory.");
        var matches = files.Select(item => ObjectAt(item, "cwr entry")).Where(item => {
            string path = TextField(item, "path");
            return Path.IsPathRooted(path) && string.Equals(Path.GetFullPath(path), cwr, StringComparison.OrdinalIgnoreCase);
        }).ToArray();
        Require(matches.Length == 1 && SameDigest(TextField(matches[0], "sha256"), digest)
            && Number(Field(matches[0], "size"), "CWR size") == new FileInfo(cwr).Length,
            stage + " does not identify the reopened CWR.");
        return record;
    }

    static bool NonlinearMeshExportOption(Dictionary<string,object> request, string key) {
        object value;
        if (!request.TryGetValue(key, out value)) return false;
        Require(value is bool, key + " must be Boolean.");
        return (bool)value;
    }

    static void VerifyNonlinearBlock(string requestPath, string directory) {
        string frozen = Path.Combine(directory, "request.json");
        File.Copy(requestPath, frozen);
        var r = ReadObject(frozen);
        Keys(r, "model model_sha256 cwr cwr_sha256 study configuration expected_subtype mesh_record solver_record",
            "component_sha256 export_shell_mesh export_2d_mesh export_solid_mesh");
        bool exportShellMesh = NonlinearMeshExportOption(r, "export_shell_mesh");
        bool export2dMesh = NonlinearMeshExportOption(r, "export_2d_mesh");
        bool exportSolidMesh = NonlinearMeshExportOption(r, "export_solid_mesh");
        Require(new[] { exportShellMesh, export2dMesh, exportSolidMesh }.Count(value => value) <= 1,
            "Choose at most one mesh export option.");
        string meshEvidenceFile = exportSolidMesh ? "nonlinear-solid-mesh.json" :
            export2dMesh ? "nonlinear-2d-mesh.json" : "nonlinear-shell-mesh.json";
        string model = TextField(r, "model"), cwr = TextField(r, "cwr");
        string extension = Path.GetExtension(model);
        bool isAssembly = string.Equals(extension, ".sldasm", StringComparison.OrdinalIgnoreCase);
        Require(Path.IsPathRooted(model) && Path.IsPathRooted(cwr) &&
            (isAssembly || string.Equals(extension, ".sldprt", StringComparison.OrdinalIgnoreCase)) &&
            string.Equals(Path.GetExtension(cwr), ".cwr", StringComparison.OrdinalIgnoreCase),
            "Expected absolute part or assembly and CWR paths.");
        model = Path.GetFullPath(model);
        cwr = Path.GetFullPath(cwr);
        string modelHash = TextField(r, "model_sha256"), cwrHash = TextField(r, "cwr_sha256");
        Require(SameDigest(Hash(model), modelHash) && SameDigest(Hash(cwr), cwrHash), "Approved model or CWR fingerprint differs.");
        Require(isAssembly == r.ContainsKey("component_sha256"),
            "Assembly readback requires component_sha256 for the resolved component files.");
        var componentFiles = isAssembly ? ModalComponentFiles(r) : null;
        if (isAssembly) CheckModalFiles(model, modelHash, componentFiles);
        string expected = TextField(r, "expected_subtype");
        Require(expected == "static" || expected == "dynamic", "expected_subtype must be static or dynamic.");
        int expectedCode = (int)(expected == "static" ? swsNonlinearAnalysisSubType_e.swsNonlinearAnalysisSubTypeStatic
                                                      : swsNonlinearAnalysisSubType_e.swsNonlinearAnalysisSubTypeDynamic);
        int authorizationCode = (int)swsRunAnalysisError_e.swsRunAnalysisErrorAuthorizationFailed;
        var meshPin = ObjectAt(Field(r, "mesh_record"), "mesh_record");
        var solverPin = ObjectAt(Field(r, "solver_record"), "solver_record");
        var meshed = ReadNonlinearStage(meshPin, cwr, cwrHash, 0, "Mesh");
        ReadNonlinearStage(solverPin, cwr, cwrHash, authorizationCode, "RunAnalysis");

        Require(sw.GetOpenDocumentByName(model) == null, "An unopened saved model is required for independent readback.");
        string previous = sw.IActiveDoc2 == null ? null : sw.IActiveDoc2.GetTitle();
        bool owned = true;
        int assemblyOpenWarnings = 0;
        string config = TextField(r, "configuration");
        var doc = isAssembly ? OpenModalAssembly(model, config, true, out assemblyOpenWarnings) : OpenPart(model, true, out owned);
        object evidence;
        object meshEvidence = null;
        try {
            Require(owned, "Expected a newly opened model.");
            string name = TextField(r, "study");
            Require(doc.ConfigurationManager.ActiveConfiguration.Name == config || doc.ShowConfiguration2(config),
                "Cannot activate configuration " + config);
            var manager = sim.ActiveDoc.StudyManager;
            var match = Enumerable.Range(0, manager.StudyCount).Where(i => {
                var s = manager.GetStudy(i);
                return s.Name == name && s.ConfigurationName == config;
            }).ToArray();
            Require(match.Length == 1, "Expected exactly one matching saved study and configuration.");
            manager.ActiveStudy = match[0];
            var study = manager.GetStudy(manager.ActiveStudy);
            Require(study.Name == name && study.ConfigurationName == config &&
                    doc.ConfigurationManager.ActiveConfiguration.Name == config, "Active study/configuration mismatch.");
            var assembly = isAssembly ? new {
                component_sha256 = componentFiles,
                instances = ModalAssemblyInstances(doc, componentFiles, null),
                open_warnings = assemblyOpenWarnings
            } : null;
            Require(study.AnalysisType == (int)swsAnalysisStudyType_e.swsAnalysisStudyTypeNonlinear,
                "Expected a nonlinear study, observed AnalysisType=" + study.AnalysisType);
            int subtype = study.NonlinearAnalysisSubType;
            Require(subtype == expectedCode, "Reopened NonlinearAnalysisSubType=" + subtype + ", expected " + expectedCode);
            var options = study.NonLinearStudyOptions;
            string folder = options.ResultFolderPath;
            Require(!string.IsNullOrWhiteSpace(folder), "The reopened nonlinear study has no bound result folder.");
            string bound = Path.GetFullPath(Path.Combine(folder, Path.GetFileNameWithoutExtension(model) + "-" + study.Name + ".CWR"));
            Require(string.Equals(bound, cwr, StringComparison.OrdinalIgnoreCase), "Reopened study points to another CWR.");
            var mesh = study.Mesh;
            int nodes = mesh.NodeCount, elements = mesh.ElementCount;
            Require(nodes > 0 && elements > 0 && nodes == Number(Field(meshed, "nodes"), "nodes")
                && elements == Number(Field(meshed, "elements"), "elements"), "Saved mesh counts differ from the mesh record.");
            bool resultsPresent = study.Results != null;
            Require(!resultsPresent, "Reopened study exposes Results. Inspect its result history separately.");
            evidence = new { schema_version = 1, status = "authorization_blocked", model, model_sha256 = modelHash,
                cwr, cwr_sha256 = cwrHash, study = name, configuration = config, analysis_type = study.AnalysisType,
                saved_subtype = subtype, expected_subtype = expected, active_result_cwr = bound, nodes, elements,
                mesh_code = 0, run_analysis_code = authorizationCode, mesh_record = meshPin, solver_record = solverPin,
                results_object_present = resultsPresent, use_large_displacement = options.UseLargeDisplacement2,
                use_large_strain = options.UseLargeStrain2, solver = options.SolverType,
                sw_version = sw.RevisionNumber(), simulation_version = sim.VersionNumber, assembly };
            if (exportSolidMesh) {
                Require(study.MeshType == (int)swsMeshType_e.swsMeshTypeSolid &&
                    mesh.Quality == (int)swsMeshQuality_e.swsMeshQualityHigh && !mesh.IsMeshFailed2,
                    "export_solid_mesh requires a valid high-quality solid mesh.");
                string meshDirectory = Path.Combine(directory, "mesh-reopened");
                Directory.CreateDirectory(meshDirectory);
                string nodeTable = Path.Combine(meshDirectory, "nodes.csv");
                string elementTable = Path.Combine(meshDirectory, "tet10.csv");
                ExportTet10Tables(mesh, ReadTet10NodeTable(mesh), nodeTable, elementTable);
                meshEvidence = new { schema_version = 1, source = "reopened_native_mesh", authorization_record = "nonlinear-block.json",
                    model, model_sha256 = modelHash, cwr, cwr_sha256 = cwrHash, study = name, configuration = config,
                    mesh_type = study.MeshType, mesh_quality = mesh.Quality, nodes, elements,
                    element_slots = 10, coordinate_unit = "mm",
                    node_table = new { path = "mesh-reopened/nodes.csv", sha256 = Hash(nodeTable) },
                    connectivity = new { path = "mesh-reopened/tet10.csv", sha256 = Hash(elementTable) } };
            } else if (exportShellMesh || export2dMesh) {
                int meshType = study.MeshType;
                if (export2dMesh) {
                    // The Simulation 2026 COM enum omits this observed 2D Simplification mesh type.
                    const int meshType2dSimplification = 5;
                    Require(meshType == meshType2dSimplification, "export_2d_mesh requires a 2D Simplification study.");
                } else {
                    Require(meshType == (int)swsMeshType_e.swsMeshTypeMidSurface || meshType == (int)swsMeshType_e.swsMeshTypeSurfaces,
                        "export_shell_mesh requires a shell-only study.");
                }
                var tables = ExportNativeTriangleTables(mesh, Path.Combine(directory, "mesh-reopened"));
                Require(tables.nodes == nodes && tables.elements == elements, "Exported mesh counts differ.");
                meshEvidence = new { schema_version = 1, source = "reopened_native_mesh", authorization_record = "nonlinear-block.json",
                    model, model_sha256 = modelHash, cwr, cwr_sha256 = cwrHash, study = name, configuration = config,
                    mesh_type = meshType, nodes, elements, tables.element_slots, tables.native_stride,
                    node_table = new { path = "mesh-reopened/nodes.csv", sha256 = tables.nodes_sha256 },
                    connectivity = new { path = "mesh-reopened/elements.csv", sha256 = tables.elements_sha256 },
                    raw_element_table = new { path = "mesh-reopened/elements-native.csv",
                        sha256 = Hash(Path.Combine(directory, "mesh-reopened", "elements-native.csv")) } };
            }
        } finally {
            if (owned) sw.CloseDoc(doc.GetTitle());
            if (previous != null) { int error = 0; sw.ActivateDoc3(previous, false, 0, ref error); }
        }
        Require(SameDigest(Hash(model), modelHash) && SameDigest(Hash(cwr), cwrHash), "Model or CWR changed during readback.");
        if (isAssembly) CheckModalFiles(model, modelHash, componentFiles);
        if (meshEvidence != null) Write(Path.Combine(directory, meshEvidenceFile), meshEvidence);
        Write(Path.Combine(directory, "nonlinear-block.json"), evidence);
        Console.WriteLine(Json.Serialize(evidence));
    }

    // Read a completed native mesh level without remeshing or saving the document.
    static int ReadLevel(string recordPath, string outputDirectory, bool checkListing) {
        string levelHash = Hash(recordPath);
        var fields = ReadObject(recordPath);
        if (fields.ContainsKey("kind") && object.Equals(fields["kind"],ShellBendingLevelKind))
            return ReadBendingArchive(recordPath, outputDirectory, fields, levelHash, checkListing);
        if (fields.ContainsKey("shell_definitions"))
            return ReadShellProfile(recordPath, outputDirectory, fields, levelHash, checkListing);
        var record = Json.ConvertToType<Level>(fields);
        Require(record != null && record.solver_code == 0 && record.nodes > 0 && record.elements > 0
                && !string.IsNullOrWhiteSpace(record.study), "Select a completed native level.json.");
        string folder = Path.GetDirectoryName(recordPath);
        string model = Path.Combine(folder, Path.GetFileName(record.model));
        string cwr = Path.Combine(folder, Path.GetFileName(record.cwr));
        Require(SameDigest(Hash(model), record.model_sha256), "Level model differs from the recorded fingerprint.");
        Require(sw.GetOpenDocumentByName(model) == null, "The level model is already open. Close its work copy before readback.");
        string previousTitle = sw.IActiveDoc2 == null ? null : sw.IActiveDoc2.GetTitle();
        bool owned;
        var doc = OpenPart(model, true, out owned);
        try {
            Require(owned, "A saved, unopened level model is required for independent readback.");
            var study = SelectSavedStudy(doc, record.study, null);
            string loadedCwr = BoundStudyCwr(study.StaticStudyOptions.ResultFolder, model, study.Name, cwr);
            VerifyStudyCwr(loadedCwr, cwr, record.cwr_sha256);
            var reading = ReadSavedResults(study);
            Require(reading.nodes == record.nodes && reading.elements == record.elements, "Reopened mesh counts differ from the level.");
            VerifyStudyCwr(loadedCwr, cwr, record.cwr_sha256);
            Require(SameDigest(Hash(recordPath), levelHash) && SameDigest(Hash(model), record.model_sha256),
                    "Source files changed during level readback.");
            var result = new {
                level_sha256 = levelHash, model_sha256 = record.model_sha256, cwr_sha256 = record.cwr_sha256,
                model = model, cwr = cwr, active_result_cwr = loadedCwr, study = study.Name,
                configuration = study.ConfigurationName, static_step = 1, region = "whole model",
                stress = "nodal von Mises (MPa)", displacement = "resultant (mm)", coordinates = "global (m)",
                mesh_and_fields = reading
            };
            Write(Path.Combine(outputDirectory, "fields.json"), result);
            Console.WriteLine(Json.Serialize(result));
            return checkListing ? WriteLevelListing(outputDirectory, cwr, levelHash, record.model_sha256,
                record.cwr_sha256, study.Name, study.ConfigurationName, reading.nodes, reading.elements,
                reading.ures_max_mm, reading.von_nodal_max_MPa) : 0;
        } finally {
            if (owned) sw.CloseDoc(doc.GetTitle());
            if (previousTitle != null) {
                int activationErrors = 0;
                sw.ActivateDoc3(previousTitle, false, 0, ref activationErrors);
            }
        }
    }

    sealed class ListingPeakComparison {
        public string status, unit, out_token;
        public int? out_node, cwr_node;
        public double? out_value, cwr_value, difference, rounding_window;
    }

    static ListingPeakComparison CompareListingPeak(SolverListing listing, string channel, string unit,
                                                    SavedMaximum reading, double toSI) {
        var result=new ListingPeakComparison {unit=unit,status="not_listed"};
        PrintedPeak peak;
        if (!listing.TryPeak(channel,out peak)) return result;
        double printed=PrintedValue(peak);
        Require(Finite(printed),"Invalid OUT peak: "+channel);
        result.out_token=peak.token;
        result.out_node=peak.node;
        result.out_value=printed;
        if (reading==null) {
            result.status="not_comparable";
            return result;
        }
        double actual=reading.value*toSI;
        result.cwr_node=reading.node;
        result.cwr_value=actual;
        result.difference=actual-printed;
        result.rounding_window=PrintedWindow(peak,actual);
        result.status=Math.Abs(result.difference.Value)>result.rounding_window.Value ? "value_mismatch"
            : reading.node==peak.node ? "matched" : "values_agree_nodes_differ";
        return result;
    }

    static int WriteLevelListing(string output, string cwr, string recordHash, string modelHash, string cwrHash,
                                 string study, string configuration, int nodes, int elements, SavedMaximum displacement, SavedMaximum stress) {
        string relative=SolverListingPath(cwr);
        string path=Path.Combine(Path.GetDirectoryName(cwr),relative);
        SolverListing listing=null;
        ListingPeakComparison ures=null, von=null;
        string status="not_recorded";
        if (File.Exists(path)) {
            listing=ReadSolverListing(path);
            status="unsupported_listing";
            if (listing.SingleStaticCase) {
                if (listing.flags["NUMNP"]!=nodes || listing.flags["NUME"]!=elements) {
                    status="mesh_mismatch";
                } else {
                    ures=CompareListingPeak(listing,"URES","m",displacement,0.001);
                    von=CompareListingPeak(listing,"VON","Pa",stress,1e6);
                    if (ures.status=="value_mismatch" || von.status=="value_mismatch") status="value_mismatch";
                    else if (ures.status=="not_listed" || von.status=="not_listed" || stress==null) status="partial";
                    else if (ures.status=="values_agree_nodes_differ" || von.status=="values_agree_nodes_differ")
                        status="values_agree_nodes_differ";
                    else status="matched";
                }
            }
        }
        var result=new {schema_version=1,kind="static_solver_listing_check",status,record_sha256=recordHash,
            model_sha256=modelHash,cwr_sha256=cwrHash,study=study,configuration=configuration,
            static_step=1,region="whole model",nodes=nodes,elements=elements,
            file=relative,out_sha256=listing==null ? null : listing.sha256,flags=listing==null ? null : listing.flags,
            ures,von, von_scope=stress==null ? "OUT shell surface and averaging unspecified" : "solid nodal von Mises"};
        Write(Path.Combine(output,"solver-listing.json"),result);
        Console.WriteLine("OUT/CWR: "+status);
        return status=="mesh_mismatch" || status=="value_mismatch" ? 3 : 0;
    }
}
