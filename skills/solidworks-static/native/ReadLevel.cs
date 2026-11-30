using System;
using System.IO;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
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
        Require(File.Exists(model) && File.Exists(cwr) && SameDigest(Hash(model), record.model_sha256)
                && SameDigest(Hash(cwr), record.cwr_sha256), "Level model or CWR differs from the recorded fingerprint.");
        Require(sw.GetOpenDocumentByName(model) == null, "The level model is already open. Close its work copy before readback.");
        string previousTitle = sw.IActiveDoc2 == null ? null : sw.IActiveDoc2.GetTitle();
        bool owned;
        var doc = OpenPart(model, true, out owned);
        try {
            Require(owned, "A saved, unopened level model is required for independent readback.");
            var study = SelectSavedStudy(doc, record.study, null);
            string resultFolder = study.StaticStudyOptions.ResultFolder;
            Require(!string.IsNullOrWhiteSpace(resultFolder), "The reopened study has no bound result folder.");
            string loadedCwr = Path.Combine(resultFolder, Path.GetFileName(cwr));
            Require(File.Exists(loadedCwr) && SameDigest(Hash(loadedCwr), record.cwr_sha256),
                    "The reopened study points to a different result database.");
            var reading = ReadSavedResults(study);
            Require(reading.nodes == record.nodes && reading.elements == record.elements, "Reopened mesh counts differ from the level.");
            Require(SameDigest(Hash(recordPath), levelHash) && SameDigest(Hash(model), record.model_sha256)
                    && SameDigest(Hash(cwr), record.cwr_sha256), "Source files changed during level readback.");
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
