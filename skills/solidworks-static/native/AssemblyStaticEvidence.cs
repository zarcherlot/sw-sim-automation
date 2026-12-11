using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;

public partial class StaticRunner {
    const string LegacyAssemblyStaticSchema = "saved-assembly-static/1";
    const string AssemblyStaticSchema = "saved-assembly-static/2";
    const string AssemblyStaticManifest = "assembly-static-manifest.json";
    const string AssemblySolveSchema = "saved-assembly-static-solve/1";
    const string AssemblySolveReceipt = "assembly-static-solve.json";

    static bool IsAssemblyStaticSchema(object schema) {
        return Equals(schema,AssemblyStaticSchema) || Equals(schema,LegacyAssemblyStaticSchema);
    }

    static bool AssemblyFileType(string file, string extension) {
        return string.Equals(Path.GetExtension(file),extension,StringComparison.OrdinalIgnoreCase);
    }

    static string AssemblyRelativeFile(string value) {
        var segments=value.Replace('\\','/').Split('/');
        Require(segments.All(part=>part.Length>0 && part.IndexOfAny(Path.GetInvalidFileNameChars())<0 &&
            !part.EndsWith(".") && part==part.Trim()) &&
            (AssemblyFileType(value,".sldprt") || AssemblyFileType(value,".sldasm")),
            "Expected a relative SLDPRT or SLDASM path under the assembly directory: "+value);
        return string.Join("/",segments);
    }

    static Dictionary<string,string> ModalComponentFiles(Dictionary<string,object> request) {
        var files=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        foreach (var entry in ObjectAt(request["component_sha256"],"component_sha256")) {
            string file=AssemblyRelativeFile(entry.Key);
            Require(!files.ContainsKey(file),"Duplicate component path: "+entry.Key);
            var fingerprint=entry.Value as string;
            Require(SameDigest(fingerprint,fingerprint),"Invalid component SHA-256: "+entry.Key);
            files.Add(file,fingerprint);
        }
        Require(files.Count>0,"At least one approved component file is required.");
        return files;
    }

    sealed class AssemblyStaticInputs {
        public string model, model_hash, study, configuration;
        public Dictionary<string,string> files;
        public Dictionary<string,object> instances;
        public object face_groups;
        public double scale, force_tolerance, moment_tolerance;
        public NewAssemblyStaticInputs creation;

        public string ModelFile { get { return Path.GetFileName(model); } }
        public string CwrFile { get { return Path.GetFileNameWithoutExtension(model)+"-"+study+".CWR"; } }
    }

    static AssemblyStaticInputs ReadAssemblyStaticInputs(Dictionary<string,object> request) {
        Keys(request,"model model_sha256 study configuration component_sha256 component_instances mesh_scale face_groups balance","create");
        var input=new AssemblyStaticInputs {
            model=TextField(request,"model"), model_hash=TextField(request,"model_sha256"),
            study=TextField(request,"study"), configuration=TextField(request,"configuration"),
            files=ModalComponentFiles(request), instances=ObjectAt(request["component_instances"],"component_instances"),
            scale=Number(request["mesh_scale"],"mesh_scale"), face_groups=request["face_groups"]
        };
        Require(Path.IsPathRooted(input.model) && Path.GetPathRoot(input.model).Length>2 && AssemblyFileType(input.model,".sldasm") &&
            SameDigest(input.model_hash,input.model_hash),"Expected an absolute SLDASM path and its SHA-256.");
        input.model=Path.GetFullPath(input.model);
        Require(AssemblyRelativeFile(input.ModelFile)==input.ModelFile &&
            input.CwrFile.IndexOfAny(Path.GetInvalidFileNameChars())<0,"The assembly and study must form a valid CWR name.");
        Require(input.files.Keys.Concat(new[]{input.ModelFile}).Select(Path.GetFileName).Distinct(StringComparer.OrdinalIgnoreCase)
                    .Count()==input.files.Count+1,"Approved documents must have distinct file names.");
        Require(input.scale>0 && input.instances.Count>0,"A positive mesh scale and approved component instances are required.");
        var used=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var pair in input.instances) {
            var entry=ObjectAt(pair.Value,pair.Key);
            Keys(entry,"file configuration transform");
            used.Add(AssemblyRelativeFile(TextField(entry,"file")));
            NumberArray(entry["transform"],"transform of "+pair.Key,16);
            TextField(entry,"configuration");
        }
        Require(used.SetEquals(input.files.Keys),"Instance files differ from the approved component files.");
        var groups=input.face_groups as IList;
        Require(groups!=null && groups.Count>0,"Provide at least one approved face group for regional results.");
        var balance=ObjectAt(request["balance"],"balance");
        Keys(balance,"force_tolerance_N moment_tolerance_Nm");
        input.force_tolerance=Number(balance["force_tolerance_N"],"force_tolerance_N");
        input.moment_tolerance=Number(balance["moment_tolerance_Nm"],"moment_tolerance_Nm");
        Require(input.force_tolerance>0 && input.moment_tolerance>0,"Balance tolerances must be positive.");
        if (request.ContainsKey("create")) input.creation=ReadNewAssemblyStaticInputs(request["create"],input);
        return input;
    }

    // The active part and subassembly instances define each document's immediate dependency set.
    static Dictionary<string,HashSet<string>> AssemblyDependencyGraph(AssemblyStaticInputs input) {
        var graph=new Dictionary<string,HashSet<string>>(StringComparer.OrdinalIgnoreCase);
        foreach (var file in input.files.Keys.Concat(new[]{input.ModelFile}))
            graph.Add(file,new HashSet<string>(StringComparer.OrdinalIgnoreCase));
        foreach (var pair in input.instances) {
            int slash=pair.Key.LastIndexOf('/');
            string parent=slash<0 ? input.ModelFile : AssemblyRelativeFile(TextField(
                ObjectAt(Field(input.instances,pair.Key.Substring(0,slash)),"parent assembly instance"),"file"));
            Require(AssemblyFileType(parent,".sldasm"),"Invalid parent assembly for "+pair.Key);
            string child=AssemblyRelativeFile(TextField(ObjectAt(pair.Value,pair.Key),"file"));
            Require(!string.Equals(parent,child,StringComparison.OrdinalIgnoreCase),"Circular component reference: "+pair.Key);
            graph[parent].Add(child);
        }
        return graph;
    }

    static IEnumerable<string> AssemblyRunFiles(Bundle bundle, string folder) {
        foreach (string path in Directory.EnumerateFileSystemEntries(folder)) {
            string relative=bundle.Relative(path);
            bundle.Local(relative);
            if (Directory.Exists(path)) {
                foreach (string child in AssemblyRunFiles(bundle,path)) yield return child;
            } else if (!string.Equals(relative,AssemblyStaticManifest,StringComparison.OrdinalIgnoreCase)) yield return relative;
        }
    }

    sealed class VerifiedAssemblyStatic {
        public AssemblyStaticInputs input;
        public string model, model_hash, cwr, cwr_hash;
        public Dictionary<string,string> components;
        public Dictionary<string,object> definition, work_definition, mesh, reopened;
    }

    static void CheckAssemblyBalance(Dictionary<string,object> row, AssemblyStaticInputs input) {
        var data=ObjectAt(Field(row,"balance"),"balance");
        var applied=ObjectAt(Field(data,"applied"),"applied");
        var supports=ObjectAt(Field(data,"support_union"),"support_union");
        foreach (var check in new[] {new { vector="force_N", residual="force_residual_N", norm="force_residual_norm_N",
                      tolerance="force_tolerance_N", limit=input.force_tolerance },
                                      new { vector="moment_about_global_origin_Nm", residual="moment_residual_Nm", norm="moment_residual_norm_Nm",
                      tolerance="moment_tolerance_Nm", limit=input.moment_tolerance }}) {
            NumberArray(Field(applied,check.vector),check.vector,3);
            NumberArray(Field(supports,check.vector),check.vector,3);
            NumberArray(Field(data,check.residual),check.residual,3);
            var residual=((IList)applied[check.vector]).Cast<object>().Zip(((IList)supports[check.vector]).Cast<object>(),
                (a,b)=>Number(a,check.vector)+Number(b,check.vector)).ToArray();
            var reported=((IList)data[check.residual]).Cast<object>().Select(x=>Number(x,check.residual));
            double norm=Norm(residual);
            Require(residual.Zip(reported,Close).All(same=>same) && Close(norm,Number(Field(data,check.norm),check.norm)) &&
                Number(Field(data,check.tolerance),check.tolerance)==check.limit && norm<=check.limit,
                "Assembly balance exceeds the approved tolerance: "+check.vector);
        }
    }

    static void AttachAssemblyInventory(Dictionary<string,object> manifest, Bundle bundle) {
        Require((File.GetAttributes(bundle.root)&FileAttributes.ReparsePoint)==0,"The assembly evidence directory is a link.");
        var entries=manifest["files"] as IList;
        Require(entries!=null && entries.Count>0,"Assembly manifest has no files.");
        var attached=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var item in entries) {
            var entry=ObjectAt(item,"assembly manifest file");
            Keys(entry,"path length sha256");
            string path=TextField(entry,"path");
            Require(!string.Equals(path,AssemblyStaticManifest,StringComparison.OrdinalIgnoreCase) &&
                attached.Add(path),"Duplicate or self-referencing manifest file: "+path);
            bundle.Attach(path);
            var actual=bundle.files[path];
            Require(actual.bytes==Number(entry["length"],"length") && SameDigest(actual.sha256,TextField(entry,"sha256")),
                "Assembly evidence fingerprint differs: "+path);
        }
    }

    static bool AssemblyReopenedFile(string path) {
        return path.StartsWith("reopened/",StringComparison.Ordinal);
    }

    static Dictionary<string,object> ReadAssemblySolveReceipt(Bundle bundle, string digest) {
        var receipt=ReadPinned(bundle.Local(AssemblySolveReceipt),digest);
        Keys(receipt,"schema files native_adapter_process_id");
        Require(TextField(receipt,"schema")==AssemblySolveSchema &&
            Number(receipt["native_adapter_process_id"],"solve adapter process ID")>0,
            "Invalid native assembly solve receipt.");
        AttachAssemblyInventory(receipt,bundle);
        Require(bundle.files.Keys.All(path=>path!=AssemblySolveReceipt && !AssemblyReopenedFile(path)),
            "A solve receipt cannot include reopen evidence or itself.");
        return receipt;
    }

    static VerifiedAssemblyStatic VerifyAssemblyStaticJob(Bundle bundle, string approvedRequest, bool persisted) {
        var result=new VerifiedAssemblyStatic();
        string approvedHash=Hash(approvedRequest);
        Require(SameDigest(approvedHash,bundle.files["request.json"].sha256),"Assembly request differs from the approved copy.");
        var input=ReadAssemblyStaticInputs(ReadPinned(approvedRequest,approvedHash));
        Func<string,Dictionary<string,object>> record=name=>ReadPinned(bundle.Local(name),bundle.files[name].sha256);
        string model="work/"+input.ModelFile;
        string cwr=bundle.Local(input.CwrFile);
        var database=bundle.files[input.CwrFile];
        Require(database.bytes>0 && bundle.files.Keys.Count(path=>AssemblyFileType(path,".cwr"))==1,
            "Expected exactly one nonempty native CWR in the run.");
        var cad=record("cad.json");
        Require(SameDigest(TextField(cad,"source_model_sha256"),input.model_hash) &&
            SameDigest(TextField(cad,"model_sha256"),bundle.files[model].sha256),"Assembly CAD binding differs.");
        var components=ObjectAt(cad["component_sha256"],"component_sha256");
        Require(components.Count==input.files.Count,"Saved component file count differs.");
        foreach (var file in input.files) {
            string digest=TextField(components,file.Key);
            Require(SameDigest(digest,bundle.files["work/"+file.Key].sha256) &&
                (AssemblyFileType(file.Key,".sldasm") || SameDigest(digest,file.Value)),
                "Saved component digest differs: "+file.Key);
        }
        var paths=ObjectAt(cad["saved_references"],"saved_references");
        var expectedPaths=AssemblyDependencyGraph(input);
        Require(paths.Count==expectedPaths.Count && expectedPaths.All(pair=>
            pair.Value.SetEquals(((IList)Field(paths,pair.Key)).Cast<object>().OfType<string>())),
            "Persisted reference graph differs from the approved component instances.");
        var definition=record("definition-work.json");
        if (input.creation==null)
            Require(SameJson(definition["definition"],record("definition-source.json")["definition"]),
                "Saved study definition differs from the source.");
        else {
            var source=record("creation-source.json");
            Require(Equals(source["target_study_present"],false) && TextField(source,"configuration")==input.configuration &&
                SameDigest(TextField(source,"model_sha256"),input.model_hash) &&
                SameJson(source["component_instances"],ObjectAt(definition["definition"],"definition")["component_instances"]),
                "New study is not bound to the original CAD and its approved configuration.");
            CheckNewAssemblyDefinition(input.creation,definition,null);
        }
        var state=ObjectAt(definition["definition"],"study definition");
        Require(TextField(state,"study")==input.study && TextField(state,"configuration")==input.configuration,
            "Study identity differs from the request.");
        var actualInstances=ObjectAt(state["component_instances"],"component_instances");
        Require(actualInstances.Count==input.instances.Count && input.instances.All(pair=>{
            var seen=ObjectAt(Field(actualInstances,pair.Key),pair.Key);
            var approved=ObjectAt(pair.Value,pair.Key);
            return string.Equals(AssemblyRelativeFile(TextField(seen,"file")),AssemblyRelativeFile(TextField(approved,"file")),
                StringComparison.OrdinalIgnoreCase) && TextField(seen,"configuration")==TextField(approved,"configuration") &&
                ((IList)seen["transform"]).Cast<object>().Zip(((IList)approved["transform"]).Cast<object>(),
                    (a,b)=>Math.Abs(Number(a,"transform")-Number(b,"transform"))<=1e-10).All(equal=>equal) &&
                ((IList)seen["transform"]).Count==16;
        }),"Resolved component instances differ from approval.");

        var mesh=record("mesh.json");
        var solver=record("solver.json");
        var meshDigest=mesh["mesh_only_cwr_sha256"] as string;
        Require(Number(mesh["code"],"mesh code")==0 && Equals(mesh["failed"],false) &&
            Number(mesh["scale"],"mesh scale")==input.scale &&
            Number(mesh["nodes"],"nodes")>0 && Number(mesh["elements"],"elements")>0,
            "Mesh stage did not succeed at the approved mesh scale.");
        Require(Number(solver["code"],"solver code")==0 &&
            Equals(solver["mesh_only_cwr_sha256"],meshDigest) &&
            (meshDigest==null || (SameDigest(meshDigest,meshDigest) && !SameDigest(meshDigest,database.sha256))) &&
            SameDigest(TextField(solver,"solved_cwr_sha256"),database.sha256),
            "Solver record does not bind a fresh successful CWR.");
        if (persisted) {
            var save=record("save.json");
            Require(Equals(Field(save,"saved"),true) && Number(Field(save,"errors"),"save errors")==0,
                "The native assembly result was not saved successfully.");
        }
        result.input=input;
        result.model=bundle.Local(model);
        result.model_hash=bundle.files[model].sha256;
        result.cwr=cwr;
        result.cwr_hash=database.sha256;
        result.components=components.ToDictionary(pair=>pair.Key,pair=>(string)pair.Value,StringComparer.OrdinalIgnoreCase);
        result.definition=input.creation==null ? record("definition-source.json") : definition;
        result.work_definition=definition;
        result.mesh=mesh;
        return result;
    }

    static void CheckAssemblyBoltEvidence(Dictionary<string,object> bolt, AssemblyBoltInput approved,
            Dictionary<string,object> boundary, string cwrHash, bool workingLoad, HashSet<double> imprintNodes) {
        var parameters=ObjectAt(Field(boundary,"parameters"),"native bolt parameters");
        Require(TextField(bolt,"name")==TextField(boundary,"name") && SameDigest(TextField(bolt,"cwr_sha256"),cwrHash) &&
            Number(Field(bolt,"code"),"bolt force return code")==0 && Number(Field(bolt,"step"),"bolt step")==1 &&
            Number(Field(bolt,"native_step_count"),"published static steps")==1 &&
            TextField(bolt,"case_kind")== (workingLoad ? "working_load" : "preload_only") &&
            AssemblyVectorsMatch(Field(bolt,"axis_nut_to_head"),
                AssemblyVector(Field(parameters,"native_axis_nut_to_head"),"saved bolt axis"),"result bolt axis"),
            "Native bolt force evidence differs from the solved case or named connector.");
        foreach (var pair in new[]{new {name="head",end=approved.head,diameter=approved.head_mm},
                                  new {name="nut",end=approved.nut,diameter=approved.nut_mm}}) {
            var bearing=ObjectAt(Field(bolt,pair.name),pair.name);
            var nodes=((IList)Field(bearing,"node_ids")).Cast<object>().Select(value=>Number(value,"bearing node ID")).ToArray();
            Require(TextField(bearing,"instance")==pair.end.instance && TextField(bearing,"approved_edge_id")==pair.end.id &&
                Close(Number(Field(bearing,"bearing_radius_m"),"bolt bearing radius"),pair.diameter/2000) &&
                nodes.Length>=6 && nodes.All(id=>id>0 && id==Math.Truncate(id) && imprintNodes.Add(id)),
                "Native bolt bearing evidence differs from approval or reuses an imprint node: "+pair.name);
        }
    }

    static VerifiedAssemblyStatic VerifyAssemblyStaticManifest(Dictionary<string,object> manifest, Bundle bundle,
                                                                string approvedRequest) {
        Keys(manifest,"schema files");
        Require(IsAssemblyStaticSchema(manifest["schema"]),"Unsupported assembly static evidence schema.");
        bool legacy=Equals(manifest["schema"],LegacyAssemblyStaticSchema);
        AttachAssemblyInventory(manifest,bundle);
        Require(new HashSet<string>(AssemblyRunFiles(bundle,bundle.root),StringComparer.Ordinal).SetEquals(bundle.files.Keys),
            "Assembly run files differ from the manifest.");
        var verified=VerifyAssemblyStaticJob(bundle,approvedRequest,!legacy);
        var input=verified.input;
        var mesh=verified.mesh;
        Func<string,Dictionary<string,object>> record=name=>ReadPinned(bundle.Local(name),bundle.files[name].sha256);
        string phaseDefinition=legacy ? "definition-reopened.json" : "reopened/definition-reopened.json";
        Require(SameJson(verified.work_definition["definition"],record(phaseDefinition)["definition"]),
            "Saved study definition differs on reopen.");
        if (!legacy) {
            string receiptHash=bundle.files[AssemblySolveReceipt].sha256;
            var solved=new Bundle(bundle.root);
            var receipt=ReadAssemblySolveReceipt(solved,receiptHash);
            Require(solved.files.All(pair=>SameDigest(pair.Value.sha256,bundle.files[pair.Key].sha256)),
                "The sealed files differ from the saved solve receipt.");
            var status=record("reopened/verification.json");
            Require(SameDigest(TextField(status,"solve_receipt_sha256"),receiptHash) &&
                SameDigest(TextField(status,"model_sha256"),verified.model_hash) &&
                SameDigest(TextField(status,"cwr_sha256"),verified.cwr_hash) &&
                TextField(status,"schema")==AssemblyStaticSchema &&
                TextField(status,"study")==input.study && TextField(status,"configuration")==input.configuration &&
                Equals(Field(status,"native_solver_invoked"),false) && Equals(Field(status,"reopen_matched"),true) &&
                Number(Field(status,"native_adapter_process_id"),"reopen adapter process ID")>0 &&
                !SameJson(status["native_adapter_process_id"],receipt["native_adapter_process_id"]),
                "Independent reopen does not match the separately saved solve.");
        }
        var reopened=record("reopened/result.json");
        Require((!legacy || SameJson(record("live/result.json"),reopened)) &&
            SameDigest(TextField(reopened,"cwr_sha256"),verified.cwr_hash) &&
            TextField(reopened,"study")==input.study && TextField(reopened,"configuration")==input.configuration &&
            Number(reopened["result_step"],"result step")==1 && SameJson(mesh["nodes"],reopened["nodes"]) &&
            SameJson(mesh["elements"],reopened["elements"]),"Reopen evidence differs from the solved study.");
        var tables=ObjectAt(reopened["tables"],"tables");
        Keys(tables,"nodes.csv tet10.csv displacements.csv equivalent-stress.csv reactions.csv face-node-groups.json");
        foreach (var table in tables)
            foreach (string phase in legacy ? new[]{"live","reopened"} : new[]{"reopened"})
                Require(SameDigest(table.Value as string,bundle.files[phase+"/"+table.Key].sha256),
                    "Result table differs: "+phase+"/"+table.Key);
        CheckAssemblyBalance(reopened,input);
        if (input.creation!=null && input.creation.bolts.Length>0) {
            bool multiple=input.creation.bolts.Length>1;
            object stored=multiple ? Field(record("reopened/bolt-results.json"),"bolts") : record("reopened/bolt-result.json");
            Require(SameJson(Field(reopened,multiple ? "bolts" : "bolt"),stored),"Native bolt result records differ.");
            var bolts=multiple ? AssemblyEvidenceRows(stored,"bolt results") : new[]{ObjectAt(stored,"bolt result")};
            Require(bolts.Length==input.creation.bolts.Length,"Saved bolt result count differs from approval.");
            var definition=ObjectAt(Field(verified.work_definition,"definition"),"solved definition");
            var nativeBolts=AssemblyEvidenceRows(Field(definition,"boundaries"),"solved boundaries")
                .Where(row=>Number(Field(row,"type"),"boundary type")==AssemblyBoltType).ToArray();
            var imprintNodes=new HashSet<double>();
            for (int i=0;i<bolts.Length;i++) {
                var boundary=multiple ? nativeBolts.Single(row=>Number(
                    Field(ObjectAt(Field(row,"parameters"),"bolt parameters"),"request_index"),"bolt request index")==i)
                    : nativeBolts.Single();
                CheckAssemblyBoltEvidence(bolts[i],input.creation.bolts[i],boundary,verified.cwr_hash,
                    input.creation.HasExternalLoad,imprintNodes);
            }
        }
        verified.reopened=reopened;
        return verified;
    }
}
