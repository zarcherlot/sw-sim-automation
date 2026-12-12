using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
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
        public Dictionary<string,string> weldParts { get; set; }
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
        public Dictionary<string,object>[] source_bolt_seats;
        public Dictionary<string,object>[] work_faces;
        public Dictionary<Tuple<string,string>,string> bound_faces=new Dictionary<Tuple<string,string>,string>();
        public bool require_contact_binding;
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
        if (cad.ContainsKey("work_faces")) result.work_faces=AssemblyEvidenceRows(cad["work_faces"],"work faces");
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
            result.source_bolt_seats=OptionalAssemblyRows(source,"bolt_seats");
            Require(!source.ContainsKey("bolt_seats") || result.source_bolt_seats.Length==input.creation.bolts.Length,
                "Approved CAD bearing seats do not match the bolt inventory.");
            if (source.ContainsKey("contact_pair") && input.creation.contact!=null) {
                var pair=ObjectAt(Field(source,"contact_pair"),"approved CAD contact pair");
                Require(TextField(pair,"source_face_id")==input.creation.contact.source.id &&
                    TextField(pair,"target_face_id")==input.creation.contact.target.id,
                    "Approved CAD contact faces differ from the original request.");
                result.require_contact_binding=true;
            }
            CheckNewAssemblyDefinition(input.creation,definition,(saved,face)=>{
                var key=Tuple.Create(face.instance,face.id);
                string existing;
                Require(!result.bound_faces.TryGetValue(key,out existing) || existing==saved,
                    "One approved face maps to different work selections.");
                result.bound_faces[key]=saved;
            });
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

    const double AssemblyBoltImprintToleranceM=2e-8;

    static double BoltDot(double[] a, double[] b) {
        return a.Zip(b,(left,right)=>left*right).Sum();
    }

    static double BoltAngularGap(double[][] offsets, double[] normal) {
        var start=offsets[0];
        var angles=offsets.Select(v=>{
            var cross=new[]{start[1]*v[2]-start[2]*v[1],start[2]*v[0]-start[0]*v[2],start[0]*v[1]-start[1]*v[0]};
            return Math.Atan2(BoltDot(normal,cross),BoltDot(start,v));
        }).OrderBy(value=>value).ToArray();
        return angles.Skip(1).Concat(new[]{angles[0]+2*Math.PI}).Zip(angles,(next,current)=>next-current).Max();
    }

    static double CheckAssemblyBoltForce(double[] raw, double[] axis, AssemblyStaticInputs input,
            AssemblyBoltInput approved, string name) {
        Require(raw.Length==16 && raw.All(Finite),"Unexpected native bolt force and moment array.");
        var axial=raw.Skip(4).Take(3).ToArray();
        var shear=raw.Take(3).ToArray();
        double signedAxial=BoltDot(axial,axis);
        // Native connector component and resultant columns are stored at different precisions.
        double axialRoundoff=2e-7*Math.Max(1,raw[7]), shearRoundoff=2e-7*Math.Max(1,raw[3]);
        Require(signedAxial>0 && Math.Abs(signedAxial-raw[7])<=axialRoundoff && raw[3]>=0 &&
            Norm(axial.Zip(axis,(component,direction)=>component-signedAxial*direction).ToArray())<=axialRoundoff &&
            Math.Abs(Norm(shear)-raw[3])<=shearRoundoff && Math.Abs(BoltDot(shear,axis))<=shearRoundoff,
            "Native connector forces differ from the approved bolt axis and reported resultants: "+name);
        if (!input.creation.HasExternalLoad)
            Require(Math.Abs(signedAxial-approved.preload_N)<=input.force_tolerance &&
                (input.creation.bolts.Length>1 || raw[3]<=input.force_tolerance),
                "Preload-only bolt force differs from the approved axial preload or exceeds the single-bolt shear tolerance: "+name);
        return signedAxial;
    }

    static Dictionary<int,double[]> AssemblyField(Bundle bundle, string name, string header, double count,
            Dictionary<int,double[]> nodes=null) {
        string key="reopened/"+name;
        var rows=new Dictionary<int,double[]>();
        int width=header.Split(',').Length-1;
        using (var stream=File.OpenRead(bundle.Local(key)))
        using (var hash=System.Security.Cryptography.SHA256.Create()) {
            Require(SameDigest(BitConverter.ToString(hash.ComputeHash(stream)).Replace("-",""),bundle.files[key].sha256),
                "Assembly table fingerprint changed: "+name);
            stream.Position=0;
            using (var reader=new StreamReader(stream)) {
                Require(reader.ReadLine()==header,"Unexpected assembly header or units: "+name);
                string line;
                while ((line=reader.ReadLine())!=null) {
                    var fields=line.Split(',');
                    int id=0;
                    Require(fields.Length==width+1 && int.TryParse(fields[0],NumberStyles.None,CultureInfo.InvariantCulture,out id)
                        && id>0 && !rows.ContainsKey(id) && (nodes==null || nodes.ContainsKey(id)),
                        "Invalid, unknown or repeated assembly row ID: "+name);
                    var values=new double[width];
                    for (int i=0;i<width;i++)
                        Require(double.TryParse(fields[i+1],NumberStyles.Float,CultureInfo.InvariantCulture,out values[i])
                            && Finite(values[i]),"Invalid assembly field: "+name);
                    rows.Add(id,values);
                }
            }
        }
        Require(rows.Count==count,"Assembly row count differs from the solved mesh: "+name);
        return rows;
    }

    static int AssemblyIndex(object raw, string label, int minimum) {
        double n=Number(raw,label);
        Require(n>=minimum && n<=int.MaxValue && n==Math.Truncate(n),"Invalid assembly index: "+label);
        return (int)n;
    }

    // Compare JSON and round-trip CSV numbers, without a physical tolerance or a zero cutoff.
    static bool SameAssemblyField(double a, double b) {
        return Finite(a) && Finite(b) && Math.Abs(a-b)<=8e-15*Math.Max(Math.Abs(a),Math.Abs(b));
    }

    static void CheckAssemblyPeak(object raw, string label, Dictionary<int,double[]> xyz, ICollection<int> ids,
            Func<int,double> value, bool maximum) {
        var peak=ObjectAt(raw,label);
        Keys(peak,"node value xyz_m");
        int id=AssemblyIndex(peak["node"],label,1);
        double expected=maximum ? ids.Max(value) : ids.Min(value);
        // The native exporter may report any tied node. Verify the reported node itself.
        Require(ids.Contains(id) && SameAssemblyField(value(id),expected) &&
            SameAssemblyField(Number(peak["value"],label),expected) &&
            AssemblyVector(peak["xyz_m"],label).Zip(xyz[id],SameAssemblyField).All(x=>x),
            "Assembly extremum, controlling node or coordinates disagree with archived field: "+label);
    }

    static void CheckAssemblyGroup(VerifiedAssemblyStatic job, Dictionary<string,object> request,
            Dictionary<string,object> group, Dictionary<string,object> region, int i,
            HashSet<Tuple<string,int,string>> used) {
        Keys(request,"item component selection_index","face_id selection_source");
        Keys(group,"item component selection_index selection_source persist_ref area_mm2 ids");
        Keys(region,"item component selection_index nodes displacement_extrema_mm von_nodal_max_MPa");
        var name=TextField(request,"item");
        var component=TextField(request,"component");
        var slot=AssemblyIndex(request["selection_index"],"selection_index",0);
        Require(job.input.instances.ContainsKey(component) && used.Add(Tuple.Create(name,slot,component)),
            "Unknown instance or duplicate assembly face group: "+name);
        foreach (string field in new[]{"item","component","selection_index"})
            Require(SameJson(request[field],group[field]) && SameJson(request[field],region[field]),
                "Assembly region differs from approved face group: "+name);
        var state=ObjectAt(job.work_definition["definition"],"definition");
        var boundaries=AssemblyEvidenceRows(Field(state,"boundaries"),"boundaries");
        int index=Array.FindIndex(boundaries,b=>TextField(b,"name")==name);
        bool hasId=request.ContainsKey("face_id");
        string source=request.ContainsKey("selection_source") ? TextField(request,"selection_source")
            : hasId && index<0 ? "cad_face" : "saved_study";
        string persist=TextField(group,"persist_ref");
        DecodeCadId(persist);
        Require(TextField(group,"selection_source")==source && Number(group["area_mm2"],"face area")>0,
            "Invalid archived face source or area: "+name);
        if (job.work_faces!=null) {
            var face=job.work_faces[i];
            foreach (string field in new[]{"item","component","selection_index","selection_source","persist_ref"})
                Require(SameJson(Field(face,field),group[field]),"Assembly selection differs from solve receipt: "+name);
            Require(Close(Number(face["area_mm2"],"work face area"),Number(group["area_mm2"],"reopened area")),
                "Assembly face area changed on reopen: "+name);
        }
        if (source=="saved_study") {
            Require(index>=0 && boundaries.Count(b=>TextField(b,"name")==name)==1 &&
                Number(Field(boundaries[index],"state"),"state")==0,"Expected one active saved face group: "+name);
            var selected=AssemblyEvidenceRows(Field(boundaries[index],"selected"),"selected");
            string key="boundary/"+index+"/"+slot;
            Require(slot<selected.Length && TextField(selected[slot],"kind")=="face" &&
                TextField(selected[slot],"instance")==component &&
                TextField(ObjectAt(job.work_definition["selection_ids"],"work selections"),key)==persist &&
                (!hasId || TextField(ObjectAt(job.definition["selection_ids"],"source selections"),key)==TextField(request,"face_id")),
                "Assembly group differs from saved boundary: "+name);
        } else {
            Require(source=="cad_face" && hasId,"Expected an approved CAD face: "+name);
            var id=TextField(request,"face_id");
            DecodeCadId(id);
            string saved;
            if (job.bound_faces.TryGetValue(Tuple.Create(component,id),out saved))
                Require(saved==persist,"Assembly group differs from bound CAD selection: "+name);
            else if (job.work_faces==null)
                Require(id==persist || LegacyIndependentFace(id,persist,job,component),
                    "Independent CAD face has no matching work selection: "+name);
        }
    }

    // Older receipts did not snapshot independent (non-boundary) CAD faces. Accept only
    // the same bytes or the legacy length-prefixed component path relocation, witnessed
    // by another bound selection on the same instance. Never guess from the group name.
    static bool LegacyIndependentFace(string id, string persist, VerifiedAssemblyStatic job, string component) {
        var instance=ObjectAt(job.input.instances[component],component);
        string path=Path.Combine(Path.GetDirectoryName(job.input.model),TextField(instance,"file"));
        if (path.Length>254) return false;
        var oldPath=new[]{(byte)path.Length}.Concat(System.Text.Encoding.Unicode.GetBytes(path)).ToArray();
        var bytes=DecodeCadId(id);
        var saved=DecodeCadId(persist);
        int length=oldPath.Length+saved.Length-bytes.Length;
        if (length<3 || length>509 || length%2==0) return false;
        for (int k=0;k<=bytes.Length-oldPath.Length;k++) {
            if (bytes[k]!=oldPath[0] || !bytes.Skip(k).Take(oldPath.Length).SequenceEqual(oldPath)) continue;
            var moved=saved.Skip(k).Take(length).ToArray();
            if (moved[0]*2+1!=length) return false;
            string dest=System.Text.Encoding.Unicode.GetString(moved,1,length-1);
            if (!dest.EndsWith("\\work\\"+Path.GetFileName(path),StringComparison.OrdinalIgnoreCase)) return false;
            Func<byte[],byte[]> replace=data=>data.Take(k).Concat(moved).Concat(data.Skip(k+oldPath.Length)).ToArray();
            return replace(bytes).SequenceEqual(saved) && job.bound_faces.Any(pair=>pair.Key.Item1==component &&
                DecodeCadId(pair.Key.Item2).Skip(k).Take(oldPath.Length).SequenceEqual(oldPath) &&
                replace(DecodeCadId(pair.Key.Item2)).SequenceEqual(DecodeCadId(pair.Value)));
        }
        return false;
    }

    static Dictionary<int,double[]> CheckAssemblyFields(Bundle bundle, VerifiedAssemblyStatic job,
            Dictionary<string,object> result, Dictionary<string,object> groups) {
        int n=AssemblyIndex(result["nodes"],"nodes",1), m=AssemblyIndex(result["elements"],"elements",1);
        Require(TextField(result,"frame")=="model_global" && Number(Field(groups,"nodes"),"group nodes")==n &&
            Number(Field(groups,"elements"),"group elements")==m,"Assembly frame or group mesh counts differ.");
        var xyz=AssemblyField(bundle,"nodes.csv","id,x_mm,y_mm,z_mm",n);
        foreach (var point in xyz.Values) for (int i=0;i<3;i++) point[i]/=1000;
        var disp=AssemblyField(bundle,"displacements.csv","id,ux_mm,uy_mm,uz_mm",n,xyz);
        var stress=AssemblyField(bundle,"equivalent-stress.csv","id,von_MPa",n,xyz);
        Require(stress.Values.All(v=>v[0]>=0),"Negative nodal equivalent stress.");
        AssemblyField(bundle,"reactions.csv","id,fx_N,fy_N,fz_N,mx_N_m,my_N_m,mz_N_m",n,xyz);
        var elements=AssemblyField(bundle,"tet10.csv","id,n1,n2,n3,n4,n5,n6,n7,n8,n9,n10",m);
        Require(elements.Values.All(row=>row.Distinct().Count()==10 &&
            row.All(v=>xyz.ContainsKey(AssemblyIndex(v,"Tet10 node",1)))),"Invalid assembly Tet10 connectivity.");
        Func<int,double> von=id=>stress[id][0];
        CheckAssemblyPeak(Field(result,"ures_max_mm"),"ures_max_mm",xyz,xyz.Keys,id=>Norm(disp[id]),true);
        CheckAssemblyPeak(Field(result,"von_nodal_max_MPa"),"von_nodal_max_MPa",xyz,xyz.Keys,von,true);
        var requests=AssemblyEvidenceRows(job.input.face_groups,"face_groups");
        var sets=AssemblyEvidenceRows(Field(groups,"selection_node_sets"),"selection_node_sets");
        var regions=AssemblyEvidenceRows(Field(result,"regions"),"regions");
        Require(sets.Length==requests.Length && regions.Length==requests.Length &&
            (job.work_faces==null || job.work_faces.Length==requests.Length),"Assembly region count differs from approval.");
        var used=new HashSet<Tuple<string,int,string>>();
        for (int i=0;i<sets.Length;i++) {
            var region=regions[i];
            CheckAssemblyGroup(job,requests[i],sets[i],region,i,used);
            var list=sets[i]["ids"] as IList;
            Require(list!=null && list.Count>0 && list.Count==Number(region["nodes"],"regional node count"),
                "Invalid assembly face node count.");
            var ids=new HashSet<int>();
            foreach (var raw in list) {
                int id=AssemblyIndex(raw,"face node",1);
                Require(xyz.ContainsKey(id) && ids.Add(id),"Unknown or repeated assembly face node.");
            }
            CheckAssemblyPeak(region["von_nodal_max_MPa"],"regional von_MPa",xyz,ids,von,true);
            var extrema=AssemblyEvidenceRows(region["displacement_extrema_mm"],"displacement_extrema_mm");
            Require(extrema.Length==3,"Expected three signed displacement components.");
            for (int k=0;k<3;k++) {
                string channel="U"+"XYZ"[k];
                Keys(extrema[k],"component minimum maximum");
                Require(TextField(extrema[k],"component")==channel,"Unexpected displacement component: "+channel);
                CheckAssemblyPeak(extrema[k]["minimum"],channel+" minimum",xyz,ids,id=>disp[id][k],false);
                CheckAssemblyPeak(extrema[k]["maximum"],channel+" maximum",xyz,ids,id=>disp[id][k],true);
            }
        }
        return xyz;
    }

    static double[] CheckAssemblyBoltImprint(Dictionary<string,object> bearing, AssemblyBoltEnd end, double diameter,
            double shank, double[] outward, Dictionary<int,double[]> positions, HashSet<int> imprintNodes,
            Dictionary<string,object> sourceSeat) {
        var center=AssemblyVector(Field(bearing,"center_m"),"bearing center");
        var normal=AssemblyVector(Field(bearing,"normal"),"bearing normal");
        double radius=Number(Field(bearing,"bearing_radius_m"),"bolt bearing radius");
        double hole=Number(Field(bearing,"hole_radius_m"),"bolt hole radius");
        DecodeCadId(TextField(bearing,"bearing_face_id"));
        DecodeCadId(TextField(bearing,"resolved_edge_id"));
        Require(TextField(bearing,"instance")==end.instance && TextField(bearing,"approved_edge_id")==end.id &&
            Close(radius,diameter/2000) && hole>=shank/2000 && radius>hole+1e-8 &&
            Close(Norm(normal),1) && BoltDot(normal,outward)>.999999,
            "Native bolt bearing geometry differs from approval: "+end.instance);
        if (sourceSeat!=null)
            Require(TextField(sourceSeat,"instance")==end.instance && TextField(sourceSeat,"approved_edge_id")==end.id &&
                Norm(AssemblyVector(Field(sourceSeat,"center_m"),"approved seat center").Zip(center,(a,b)=>a-b).ToArray())
                    <=AssemblyBoltImprintToleranceM &&
                AssemblyVectorsMatch(Field(sourceSeat,"normal"),normal,"approved seat normal") &&
                Close(Number(Field(sourceSeat,"hole_radius_m"),"approved hole radius"),hole) &&
                Close(Number(Field(sourceSeat,"bearing_radius_m"),"approved bearing radius"),radius),
                "Reopened bolt seat differs from the approved CAD geometry: "+end.instance);
        var ids=Field(bearing,"node_ids") as IList;
        Require(ids!=null && ids.Count>=6,"A bearing imprint needs at least six distinct mesh nodes.");
        var offsets=new List<double[]>();
        foreach (var value in ids) {
            double id=Number(value,"bearing node ID");
            double[] position=null;
            Require(id>0 && id<=int.MaxValue && id==Math.Truncate(id) && positions.TryGetValue((int)id,out position),
                "A bearing imprint node is absent from the archived mesh: "+id);
            Require(imprintNodes.Add((int)id),"A bearing imprint node is reused: "+id);
            var offset=position.Zip(center,(a,b)=>a-b).ToArray();
            Require(Math.Abs(BoltDot(offset,normal))<=AssemblyBoltImprintToleranceM &&
                Math.Abs(Norm(offset)-radius)<=AssemblyBoltImprintToleranceM,
                "A mesh node lies outside the approved bolt imprint circle: "+id);
            offsets.Add(offset);
        }
        double gap=BoltAngularGap(offsets.ToArray(),normal);
        Require(gap<Math.PI && Math.Abs(gap-Number(Field(bearing,"max_angular_gap_rad"),"bearing angular gap"))<=1e-7,
            "Archived bearing nodes do not cover the reported bolt imprint.");
        return center;
    }

    static void CheckAssemblyBoltEvidence(Dictionary<string,object> bolt, AssemblyBoltInput approved,
            Dictionary<string,object> boundary, VerifiedAssemblyStatic job, Dictionary<int,double[]> positions,
            HashSet<int> imprintNodes, Dictionary<string,object> sourceSeats) {
        var input=job.input;
        var parameters=ObjectAt(Field(boundary,"parameters"),"native bolt parameters");
        var axis=AssemblyVector(Field(parameters,"native_axis_nut_to_head"),"saved bolt axis");
        string name=TextField(bolt,"name");
        Require(name==TextField(boundary,"name") && SameDigest(TextField(bolt,"cwr_sha256"),job.cwr_hash) &&
            Number(Field(bolt,"code"),"bolt force return code")==0 && Number(Field(bolt,"step"),"bolt step")==1 &&
            Number(Field(bolt,"native_step_count"),"published static steps")==1 &&
            TextField(bolt,"case_kind")== (input.creation.HasExternalLoad ? "working_load" : "preload_only") &&
            TextField(bolt,"unit_system")=="SI" && TextField(bolt,"frame")=="assembly_global" && Close(Norm(axis),1) &&
            AssemblyVectorsMatch(Field(bolt,"axis_nut_to_head"),axis,"result bolt axis"),
            "Native bolt force evidence differs from the solved case or named connector.");

        var data=Field(bolt,"data_raw");
        NumberArray(data,"native bolt force array",16);
        var raw=((IList)data).Cast<object>().Select(v=>Number(v,"native bolt force array")).ToArray();
        double signedAxial=CheckAssemblyBoltForce(raw,axis,input,approved,name);
        Require(Close(Number(Field(bolt,"axial_signed_N"),"reported signed axial force"),signedAxial) &&
            Close(Number(Field(bolt,"shear_resultant_N"),"reported shear resultant"),raw[3]) &&
            AssemblyVectorsMatch(Field(bolt,"axial_N"),raw.Skip(4).Take(3).ToArray(),"reported axial force") &&
            AssemblyVectorsMatch(Field(bolt,"shear_N"),raw.Take(3).ToArray(),"reported shear force"),
            "Reported bolt axial or shear force disagrees with the native force array: "+name);

        var centers=new double[2][];
        var ends=new[]{new {name="head",end=approved.head,diameter=approved.head_mm,sign=1},
                       new {name="nut",end=approved.nut,diameter=approved.nut_mm,sign=-1}};
        for (int i=0;i<ends.Length;i++) {
            var end=ends[i];
            centers[i]=CheckAssemblyBoltImprint(ObjectAt(Field(bolt,end.name),end.name),end.end,end.diameter,approved.shank_mm,
                axis.Select(v=>end.sign*v).ToArray(),positions,imprintNodes,
                sourceSeats==null ? null : ObjectAt(Field(sourceSeats,end.name),end.name));
        }
        var span=centers[0].Zip(centers[1],(head,nut)=>head-nut).ToArray();
        double spanLength=Norm(span);
        Require(spanLength>1e-8 && Norm(span.Zip(axis,(offset,component)=>offset-spanLength*component).ToArray())<=1e-8,
            "Archived bearing centers do not follow the approved nut-to-head axis: "+name);
    }

    static void CheckAssemblyContactEvidence(Dictionary<string,object> contact, VerifiedAssemblyStatic job,
            Dictionary<string,object> reopened) {
        var input=job.input;
        var solved=job.work_definition;
        var approved=input.creation.contact;
        Require(Number(Field(contact,"step"),"contact result step")==1 && TextField(contact,"frame")=="assembly_global" &&
            TextField(contact,"source_instance")==approved.source.instance && TextField(contact,"target_instance")==approved.target.instance &&
            Close(Number(Field(contact,"friction_coefficient"),"contact friction coefficient"),approved.coefficient),
            "Native contact result differs from the approved instances, step or friction.");
        Require(!job.require_contact_binding || contact.ContainsKey("binding"),
            "Missing approved face and CWR binding in the native contact result.");
        if (contact.ContainsKey("binding")) {
            var binding=ObjectAt(Field(contact,"binding"),"contact result binding");
            Require(SameDigest(TextField(binding,"cwr_sha256"),job.cwr_hash) &&
                TextField(binding,"source_face_id")==approved.source.id &&
                TextField(binding,"target_face_id")==approved.target.id,
                "Native contact result does not bind the approved face selections and CWR.");
        }
        var interactions=ObjectAt(Field(ObjectAt(Field(solved,"definition"),"solved definition"),"contacts"),"study interactions");
        var sets=AssemblyEvidenceRows(Field(interactions,"sets"),"local interactions");
        int index=Array.FindIndex(sets,row=>Number(Field(row,"ContactSetType"),"contact type")==LocalAssemblyNoPenetration);
        Require(index>=0,"The approved no-penetration contact is absent from the saved definition.");
        var solvedIds=ObjectAt(Field(solved,"selection_ids"),"solved selection IDs");
        var reopenedIds=ObjectAt(Field(reopened,"selection_ids"),"reopened selection IDs");
        foreach (string side in new[]{"source","target"}) {
            string key="contacts/"+index+"/"+side+"/0";
            Require(Number(Field(AssemblyEvidenceRows(Field(sets[index],side),"contact side").Single(),"selection_code"),
                "contact selection code")==0 && TextField(solvedIds,key)==TextField(reopenedIds,key),
                "Native contact face selection differs on reopen: "+side);
        }
        var observations=AssemblyEvidenceRows(Field(contact,"observations"),"contact force observations");
        var types=approved.coefficient>0 ? new[]{"normal","friction"} : new[]{"normal"};
        Require(observations.Select(row=>TextField(row,"type")).SequenceEqual(types),
            "Required normal or friction contact force observations are missing.");
        string activation="below_force_tolerance";
        foreach (var row in observations) {
            string type=TextField(row,"type");
            Require(Number(Field(row,"source_code"),"source contact result code")==0 &&
                Number(Field(row,"target_code"),"target contact result code")==0,
                "Native contact result query failed: "+type);
            var source=AssemblyVector(Field(row,"source_N"),"source contact force");
            var target=AssemblyVector(Field(row,"target_N"),"target contact force");
            var residual=source.Zip(target,(a,b)=>a+b).ToArray();
            var stored=AssemblyVector(Field(row,"residual_N"),"contact residual");
            for (int i=0;i<3;i++) {
                // JSON Decimal -> Double can round each operand before cancellation.
                // Bound this serialization check separately from either physical balance test.
                const double eps=2.2204460492503131e-16;
                double scale=Math.Max(Math.Abs(source[i]),Math.Max(Math.Abs(target[i]),Math.Abs(residual[i])));
                double allowance=Math.Max(1e-12,Math.Min(1e-9,4*eps*scale));
                Require(Finite(residual[i]) && Math.Abs(stored[i]-residual[i])<=allowance,
                    "Inconsistent contact residual: "+type+" "+"XYZ"[i]);
            }
            Require(Norm(residual)<=input.force_tolerance && Norm(stored)<=input.force_tolerance,
                "Contact action–reaction exceeds the approved tolerance: "+type);
            if (type=="normal" && Math.Max(Norm(source),Norm(target))>input.force_tolerance) activation="active";
        }
        Require(TextField(contact,"activation")==activation,"Reported contact activation differs from the normal forces.");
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
        var reopenDefinition=record(phaseDefinition);
        Require(SameJson(verified.work_definition["definition"],reopenDefinition["definition"]),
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
        Require(SameJson(Field(verified.work_definition,"selection_ids"),Field(reopenDefinition,"selection_ids")),
            "Assembly work selections differ on reopen.");
        var positions=CheckAssemblyFields(bundle,verified,reopened,record("reopened/face-node-groups.json"));
        CheckAssemblyBalance(reopened,input);
        if (input.creation!=null && input.creation.contact!=null) {
            const string contactPath="reopened/contact-result.json";
            Require(reopened.ContainsKey("local_contact") && bundle.files.ContainsKey(contactPath),
                "Missing native contact result for the approved no-penetration pair.");
            var contact=record(contactPath);
            Require(SameJson(Field(reopened,"local_contact"),contact),"Native contact result records differ.");
            CheckAssemblyContactEvidence(contact,verified,reopenDefinition);
        }
        if (input.creation!=null && input.creation.bolts.Length>0) {
            bool multiple=input.creation.bolts.Length>1;
            object stored=multiple ? Field(record("reopened/bolt-results.json"),"bolts") : record("reopened/bolt-result.json");
            Require(SameJson(Field(reopened,multiple ? "bolts" : "bolt"),stored),"Native bolt result records differ.");
            var bolts=multiple ? AssemblyEvidenceRows(stored,"bolt results") : new[]{ObjectAt(stored,"bolt result")};
            Require(bolts.Length==input.creation.bolts.Length,"Saved bolt result count differs from approval.");
            var definition=ObjectAt(Field(verified.work_definition,"definition"),"solved definition");
            var nativeBolts=AssemblyEvidenceRows(Field(definition,"boundaries"),"solved boundaries")
                .Where(row=>Number(Field(row,"type"),"boundary type")==AssemblyBoltType).ToArray();
            var imprintNodes=new HashSet<int>();
            for (int i=0;i<bolts.Length;i++) {
                var boundary=multiple ? nativeBolts.Single(row=>Number(
                    Field(ObjectAt(Field(row,"parameters"),"bolt parameters"),"request_index"),"bolt request index")==i)
                    : nativeBolts.Single();
                CheckAssemblyBoltEvidence(bolts[i],input.creation.bolts[i],boundary,verified,positions,imprintNodes,
                    verified.source_bolt_seats.Length==0 ? null : verified.source_bolt_seats[i]);
            }
        }
        verified.reopened=reopened;
        return verified;
    }
}
