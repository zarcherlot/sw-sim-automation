using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;

public partial class StaticRunner {
    class Fingerprint {
        public long bytes;
        public string sha256;
    }
    class Bundle {
        public readonly string root;
        public readonly SortedDictionary<string,Fingerprint> files = new SortedDictionary<string,Fingerprint>(StringComparer.Ordinal);
        public Bundle(string directory) {
            root=Path.GetFullPath(directory);
            if(root.Length>Path.GetPathRoot(root).Length) root=root.TrimEnd(Path.DirectorySeparatorChar);
            Require(Directory.Exists(root),"Missing run directory: "+root);
        }
        public string Relative(string path) {
            string full=Path.GetFullPath(path), prefix=root.TrimEnd(Path.DirectorySeparatorChar)+Path.DirectorySeparatorChar;
            Require(full.StartsWith(prefix,StringComparison.OrdinalIgnoreCase),"Outside run directory: "+path);
            return full.Substring(prefix.Length).Replace('\\','/');
        }
        public string Local(string relative) {
            Require(!string.IsNullOrEmpty(relative) && !Path.IsPathRooted(relative) &&
                relative.Split('/').All(p=>p.Length>0 && p!="." && p!=".." && p.IndexOfAny(Path.GetInvalidFileNameChars())<0),
                "Invalid run-relative path: "+relative);
            var path=root;
            foreach (var part in relative.Split('/')) {
                path=Path.Combine(path,part);
                if (File.Exists(path) || Directory.Exists(path))
                    Require((File.GetAttributes(path)&FileAttributes.ReparsePoint)==0,"Linked evidence: "+relative);
            }
            return path;
        }
        // Hash and decode the same open file. Large native binaries are streamed.
        public string Attach(string relative, bool readText=false) {
            string path=Local(relative);
            using(var f=File.OpenRead(path))
            using(var h=SHA256.Create()) {
                var fp=new Fingerprint {bytes=f.Length,sha256=BitConverter.ToString(h.ComputeHash(f)).Replace("-","").ToLowerInvariant()};
                files.Add(relative,fp);
                if(!readText) return null;
                f.Position=0;
                using(var reader=new StreamReader(f,Encoding.UTF8,true)) return reader.ReadToEnd();
            }
        }
        public Dictionary<string,object> ReadRecord(string relative) {
            return ObjectAt(Json.DeserializeObject(Attach(relative,true)),relative);
        }
    }
    static bool SamePath(string a,string b) {
        return string.Equals(Path.GetFullPath(a),Path.GetFullPath(b),StringComparison.OrdinalIgnoreCase);
    }
    static string LevelFile(Bundle bundle,string folder,string recorded,string extension,bool relocated) {
        Require(Path.IsPathRooted(recorded) && Path.GetExtension(recorded).Equals(extension,StringComparison.OrdinalIgnoreCase),
            folder+": invalid "+extension+" reference.");
        string relative=folder+"/"+Path.GetFileName(recorded);
        var path=bundle.Local(relative);
        if(relocated) Require(Path.GetFullPath(recorded).EndsWith("\\"+relative.Replace('/','\\'),StringComparison.OrdinalIgnoreCase),
            relative+": original location disagrees.");
        else Require(SamePath(recorded,path),relative+": belongs to another run or level.");
        return relative;
    }
    static object SolverLog(string text,Level row,string path) {
        int? equations=null;
        string solver=null;
        foreach(string line in text.Split('\n')) {
            var parts=line.Trim().Split(new[]{'='},2);
            if(parts.Length!=2) continue;
            var key=parts[0].Trim(); string value=parts[1].Trim();
            if(key=="SOLVER TYPE ACTUALLY USED") solver=value;
            if(key=="Number of Equations (NEQ)") equations=int.Parse(value);
            if(key=="Number of Nodal points (NUMNP)") Require(int.Parse(value)==row.nodes,path+": node count differs.");
            if(key=="Number of Elements (NUME)") Require(int.Parse(value)==row.elements,path+": element count differs.");
        }
        return new {path=path,actual=solver,equations=equations,linear_static_end=text.Contains("Linear-static-solver-End")};
    }
    static void CheckLevelShape(Dictionary<string,object> raw,string path,bool versioned) {
        const string required="study model cwr cwr_sha256 element_size_mm volume_m3 force_residual_ratio nodes elements solver_code mesh_quality large_displacement soft_spring inertial_relief fixed_box_m response_box_m body_force_N gravity_m_s2 fixed_area_m2 response_area_m2 material_readback live reopened";
        foreach(var key in required.Split(' ')) Require(raw.ContainsKey(key) && raw[key]!=null,path+": missing "+key);
        foreach(var key in new[]{"live","reopened"}) {
            var m=ObjectAt(raw[key],path+"."+key);
            Keys(m,"node face_nodes value_mm node_xyz_m reaction_N");
            foreach(var n in new[]{"node","face_nodes"}) Require(m[n] is int,path+": invalid "+key+"."+n);
            Number(m["value_mm"],"value_mm"); NumberArray(m["node_xyz_m"],"node_xyz_m",3); NumberArray(m["reaction_N"],"reaction_N",3);
        }
        foreach(var key in new[]{"nodes","elements","solver_code","mesh_quality"}) Require(raw[key] is int,path+": invalid "+key);
        foreach(var key in new[]{"large_displacement","inertial_relief","soft_spring"}) Require(raw[key] is bool,path+": invalid "+key);
        foreach(var key in new[]{"element_size_mm","volume_m3","force_residual_ratio","fixed_area_m2","response_area_m2"}) Number(raw[key],path+"."+key);
        foreach(var key in new[]{"fixed_box_m","response_box_m"}) NumberArray(raw[key],path+"."+key,6);
        foreach(var key in new[]{"body_force_N","gravity_m_s2"}) NumberArray(raw[key],path+"."+key,3);
        var material=ObjectAt(raw["material_readback"],path+".material_readback");
        Keys(material,"name young_pa poisson density_kg_m3");
        foreach(var key in new[]{"young_pa","poisson","density_kg_m3"}) Number(material[key],path+"."+key);
        if(versioned)
            foreach(var key in new[]{"input_sha256","request_sha256","model_sha256"}) TextField(raw,key);
    }
    class Evidence {
        public Request request;
        public GateResult gates;
        public Level last;
        public Dictionary<string,object> frozenProvenance;
        public string modelHash,requestHash,provenanceHash;
        public List<object> levels=new List<object>();
    }
    static Evidence ReadRun(Bundle bundle,string summaryFile,bool relocated) {
        var summary=bundle.ReadRecord(summaryFile);
        string prefix=summaryFile.Substring(0,summaryFile.LastIndexOf('/')+1);
        string requestFile=prefix+"request.json";
        var result=new Evidence {request=ReadRequest(bundle.ReadRecord(requestFile)),modelHash=TextField(summary,"input_sha256"),
            requestHash=bundle.files[requestFile].sha256};
        var r=result.request;
        Require(r.model_sha256==null || SameDigest(r.model_sha256,result.modelHash),requestFile+": approved CAD fingerprint differs.");
        if (r.direction!=null) {
            var direction=Field(summary,"direction");
            NumberArray(direction,"direction",3);
            Require(Json.ConvertToType<double[]>(direction).SequenceEqual(r.direction),summaryFile+": projection direction differs.");
        }
        if(summary.ContainsKey("provenance_sha256") && summary["provenance_sha256"]!=null)
            result.provenanceHash=TextField(summary,"provenance_sha256");
        if(result.provenanceHash!=null) {
            string proof=prefix+"provenance.json";
            result.frozenProvenance=bundle.ReadRecord(proof);
            Require(SameDigest(result.provenanceHash,bundle.files[proof].sha256) &&
                SameDigest(TextField(result.frozenProvenance,"request_sha256"),result.requestHash),proof+": frozen provenance mismatch.");
        }
        Require(TextField(summary,"engineering_requirement")=="not_specified",summaryFile+": unsupported engineering requirement.");
        Require(SameDigest(TextField(summary,"request_sha256"),result.requestHash),requestFile+": request hash differs from summary.");
        Require(TextField(summary,"component")==r.component && TextField(summary,"extreme")==r.extreme &&
            TextField(summary,"unit")=="mm" && (string.IsNullOrEmpty(r.configuration) || TextField(summary,"configuration")==r.configuration),
            summaryFile+": metric or configuration differs from request.");
        Require(Number(Field(summary,"mesh_relative_tolerance"),"mesh tolerance")==r.mesh_rel_tol &&
            Number(Field(summary,"balance_relative_tolerance"),"balance tolerance")==r.balance_rel_tol,summaryFile+": tolerances differ from request.");
        var rows=Field(summary,"levels") as IList;
        Require(rows!=null && rows.Count>=2 && rows.Count<=r.mesh_mm.Length,summaryFile+": invalid completed level count.");
        bool versioned=summary.ContainsKey("schema_version");
        if(versioned) Require(Number(summary["schema_version"],"schema_version")==2,"Unsupported native summary version.");
        var levels=new List<Level>();
        string originalRoot=null;
        for(int i=0;i<rows.Count;i++) {
            string folder=prefix+"level-"+(i+1), recordFile=folder+"/level.json";
            var raw=bundle.ReadRecord(recordFile);
            Require(SameJson(rows[i],raw),recordFile+": differs from summary.");
            CheckLevelShape(raw,recordFile,versioned);
            var row=Json.ConvertToType<Level>(raw);
            string model=LevelFile(bundle,folder,row.model,".sldprt",relocated);
            string cwr=LevelFile(bundle,folder,row.cwr,".cwr",relocated);
            foreach(var pair in new[]{new[]{row.model,model},new[]{row.cwr,cwr}}) {
                string abs=Path.GetFullPath(pair[0]);
                string root=abs.Substring(0,abs.Length-pair[1].Length);
                if(originalRoot==null) originalRoot=root;
                Require(string.Equals(root,originalRoot,StringComparison.OrdinalIgnoreCase),recordFile+": mixed original run roots.");
            }
            bundle.Attach(model); bundle.Attach(cwr);
            Require(bundle.files[model].bytes>0 && bundle.files[cwr].bytes>0 && SameDigest(row.cwr_sha256,bundle.files[cwr].sha256),cwr+": missing data or CWR hash mismatch.");
            if(versioned) {
                Require(SameDigest(row.model_sha256,bundle.files[model].sha256),model+": model hash mismatch.");
                Require(SameDigest(row.input_sha256,result.modelHash) && SameDigest(row.request_sha256,result.requestHash),recordFile+": input or request hash mismatch.");
            }
            string stem=folder+"/"+Path.GetFileNameWithoutExtension(model)+"-"+row.study;
            string log=stem+"-BenchMark-Solver.txt";
            object solver=null;
            if(File.Exists(bundle.Local(log))) solver=SolverLog(bundle.Attach(log,true),row,log);
            foreach(string sidecar in new[]{stem+".gsz",folder+"/PerformanceLog.txt",folder+"/"+SolverListingPath(cwr)})
                if(File.Exists(bundle.Local(sidecar))) bundle.Attach(sidecar);
            result.levels.Add(new {record=recordFile,model=model,cwr=cwr,solver=solver,
                input_sha256=result.modelHash,request_sha256=result.requestHash,model_sha256=bundle.files[model].sha256,cwr_sha256=bundle.files[cwr].sha256});
            levels.Add(row);
        }
        result.last=levels.Last();
        result.gates=Replay(r,levels);
        Require(summary.ContainsKey("mesh_relative_change"),summaryFile+": missing mesh_relative_change.");
        var change=summary["mesh_relative_change"];
        Require(result.gates.mesh_relative_change.HasValue ? change!=null && Close(Number(change,"mesh change"),result.gates.mesh_relative_change.Value) : change==null,
            summaryFile+": recorded mesh change differs.");
        Require(object.Equals(Field(summary,"valid"),result.gates.valid),summaryFile+": recorded validity differs.");
        if(versioned) Require(TextField(summary,"stop_reason")==result.gates.stop_reason,summaryFile+": recorded stop reason differs.");
        Require(result.gates.valid || levels.Count==r.mesh_mm.Length,summaryFile+": incomplete solve.");
        return result;
    }
    static string ValueMode(Dictionary<string,object> source,string extreme) {
        string mode=TextField(source,"value_mode");
        Require(mode=="signed" || (mode=="negative_magnitude" && extreme=="min") ||
            (mode=="positive_magnitude" && extreme=="max"),"value_mode is incompatible with extreme.");
        return mode;
    }
    static SortedDictionary<string,Fingerprint> ApprovedFingerprints(Dictionary<string,object> inputRefs) {
        var inputs=new SortedDictionary<string,Fingerprint>(StringComparer.Ordinal);
        foreach(var entry in inputRefs) {
            var input=ObjectAt(entry.Value,entry.Key);
            string path=TextField(input,"path");
            Require(Path.IsPathRooted(path),"Expected absolute input path: "+entry.Key);
            string digest=Hash(path);
            Require(SameDigest(TextField(input,"sha256"),digest),entry.Key+": frozen input changed: "+path);
            inputs.Add(entry.Key,new Fingerprint {bytes=new FileInfo(path).Length,sha256=digest});
        }
        return inputs;
    }
    static object BuildSeal(Bundle bundle,string summaryFile,string inspectionFile,string provenanceFile,
                            Dictionary<string,object> source,bool relocated) {
        var data=ReadRun(bundle,summaryFile,relocated);
        var r=data.request;
        if(data.provenanceHash!=null) provenanceFile=summaryFile.Substring(0,summaryFile.LastIndexOf('/')+1)+"provenance.json";
        var inspection=bundle.ReadRecord(inspectionFile);
        Require(SamePath(TextField(inspection,"model"),r.model) && SameDigest(TextField(inspection,"sha256"),data.modelHash),
            inspectionFile+": inspected model differs from solve.");
        var inputRefs=ObjectAt(Field(source,"inputs"),"inputs");
        var inputs=ApprovedFingerprints(inputRefs);
        Require(inputs.ContainsKey("model") && SameDigest(inputs["model"].sha256,data.modelHash),"model: input hash differs from summary.");
        var allowedModel=ObjectAt(inputRefs["model"],"inputs.model");
        Require(relocated || SamePath(TextField(allowedModel,"path"),r.model),"model: request outside allowed inputs.");
        string mode=ValueMode(source,r.extreme);
        bool approvedPlan=source.ContainsKey("kind") && TextField(source,"kind")=="static_plan";
        if(approvedPlan)
            Keys(source,"kind schema_version source_ref spec_sha256 inspection_sha256 request_sha256 inputs value_mode original_spec matched_faces");
        Require(!approvedPlan || provenanceFile!=null,"The approved plan requires a frozen solve provenance record.");
        if(provenanceFile!=null) {
            var provenance=data.frozenProvenance ?? bundle.ReadRecord(provenanceFile);
            Require(!approvedPlan || source.Where(x=>x.Key!="inputs").All(x=>provenance.ContainsKey(x.Key) &&
                    SameJson(x.Value,provenance[x.Key])),"The submitted provenance differs from the independently approved plan.");
            Require(SameDigest(TextField(provenance,"request_sha256"),data.requestHash) &&
                SameDigest(TextField(provenance,"inspection_sha256"),bundle.files[inspectionFile].sha256) &&
                TextField(provenance,"value_mode")==mode,provenanceFile+": plan, inspection or metric differs.");
            var recorded=ObjectAt(Field(provenance,"inputs"),"provenance inputs");
            Require(recorded.Count==inputs.Count && inputs.All(x=>recorded.ContainsKey(x.Key) &&
                SameDigest(TextField(ObjectAt(recorded[x.Key],x.Key),"sha256"),x.Value.sha256)),provenanceFile+": inputs differ.");
            string plan=provenanceFile.Substring(0,provenanceFile.LastIndexOf('/')+1)+"plan.json";
            if(data.provenanceHash==null || File.Exists(bundle.Local(plan))) {
                bundle.Attach(plan);
                Require(SameDigest(bundle.files[plan].sha256,data.requestHash),plan+": differs from frozen request.");
            }
        }
        foreach(var name in new[]{"analysis-contract.json","plan.json","inspect.stdout.log","inspect.stderr.log","inspect.exit.txt",
                "solve.stdout.log","solve.stderr.log","solve.exit.txt"}) {
            if(bundle.files.ContainsKey(name) || !File.Exists(bundle.Local(name))) continue;
            bool exitFile=name.EndsWith(".exit.txt",StringComparison.Ordinal);
            string content=bundle.Attach(name,exitFile);
            if(exitFile) Require(int.Parse(content.Trim())==(name=="solve.exit.txt" && !data.gates.valid?3:0),name+": exit status conflicts with run.");
            if(name=="plan.json") Require(SameDigest(bundle.files[name].sha256,data.requestHash),name+": differs from frozen request.");
        }
        var last=data.last;
        var bodyForce=BodyForce(last);
        double residual=ForceRatio(last.reopened.reaction_N,bodyForce);
        double signed=last.reopened.value_mm;
        double value=mode=="signed"?signed:Math.Max(0,mode=="negative_magnitude"?-signed:signed);
        var final=new Dictionary<string,object>{
            {"component",r.component},{"extreme",r.extreme},{"unit","mm"},{"value_mode",mode},
            {"signed_value_mm",signed},{"value_mm",value},{"control_node",last.reopened.node},
            {"face_nodes",last.reopened.face_nodes},{"node_xyz_m",last.reopened.node_xyz_m},
            {"node_xyz_mm",last.reopened.node_xyz_m.Select(x=>x*1000).ToArray()},{"reaction_N",last.reopened.reaction_N},
            {"body_force_N",bodyForce},{"force_residual_ratio",residual},{"force_residual_percent",100*residual},
            {"mesh_relative_change",data.gates.mesh_relative_change},{"mesh_change_percent",100*data.gates.mesh_relative_change}
        };
        if(r.direction!=null) final.Add("direction",r.direction);
        return new {kind="static_run_seal",schema_version=1,summary=summaryFile,inspection=inspectionFile,provenance=provenanceFile,
            inputs=inputs,files=bundle.files,levels=data.levels,gates=data.gates,final_result=final,engineering_requirement="not_specified"};
    }
    static SupportReaction[] ReadSupportForces(Dictionary<string,object> reading) {
        var rows=Field(reading,"support_reactions") as IList;
        Require(rows!=null,"Expected support_reactions array.");
        return rows.Cast<object>().Select(raw => {
            var row=ObjectAt(raw,"support reaction");
            var support=new SupportReaction {name=TextField(row,"name"),detail=row.ContainsKey("detail") ? row["detail"] as string : null};
            object force;
            Require(row.TryGetValue("force_N",out force),"Missing support force_N.");
            if(force!=null) {
                NumberArray(force,"support force_N",3);
                support.force_N=((IList)force).Cast<object>().Select(Convert.ToDouble).ToArray();
            }
            return support;
        }).ToArray();
    }

    static SavedMaximum ReadSavedComponentPoint(Dictionary<string,object> reading, string extreme) {
        var row = ObjectAt(Field(reading, extreme), extreme);
        var node = Number(Field(row, "node"), "component node");
        Require(node >= 1 && node <= int.MaxValue && node == Math.Truncate(node), "Invalid component node.");
        var coordinates = Field(row, "xyz_m");
        NumberArray(coordinates, "component coordinates", 3);
        return new SavedMaximum {
            node = (int)node, value = Number(Field(row, "value"), "signed displacement"),
            xyz_m = ((IList)coordinates).Cast<object>().Select(Convert.ToDouble).ToArray()
        };
    }

    static void VerifySavedDisplacementComponent(Bundle bundle, Dictionary<string,string> digests,
                                                 Dictionary<string,object> summary, string component) {
        if (component == null) return;
        var cwr = TextField(summary, "cwr");
        var phasePoints = new List<SavedMaximum[]>();
        foreach (var phase in new[] {"live", "reopened"}) {
            var name = "displacement-component-" + phase + ".json";
            string digest;
            Require(digests.TryGetValue(name, out digest), "Missing requested signed displacement evidence: " + name);
            var reading = ReadPinned(bundle.Local(name), digest);
            Require(TextField(reading, "schema") == "saved-static-displacement-component/1" &&
                    TextField(reading, "component") == component && TextField(reading, "coordinate_frame") == "model_global" &&
                    TextField(reading, "region") == "all_mesh_nodes" && TextField(reading, "unit") == "mm" &&
                    Number(Field(reading, "step"), "component step") == 1 && Number(Field(summary, "step"), "saved step") == 1,
                    "Signed displacement definition differs from the approved saved study and request.");
            Require(string.Equals(TextField(reading, "cwr"), cwr, StringComparison.OrdinalIgnoreCase) &&
                    SameDigest(TextField(reading, "cwr_sha256"), digests[cwr]),
                    "Signed displacement evidence refers to a different result database.");
            var minimum = ReadSavedComponentPoint(reading, "minimum");
            var maximum = ReadSavedComponentPoint(reading, "maximum");
            Require(minimum.value <= maximum.value, "Reversed signed displacement extrema.");
            phasePoints.Add(new[] {minimum, maximum});
        }
        Require(phasePoints[0].Zip(phasePoints[1], SameMaximum).All(same => same),
                "Signed displacement extrema differ after reopen.");
    }

    static void VerifyUnmeshedCurvatureMesh(Bundle bundle, Dictionary<string,string> digests,
                                           Dictionary<string,object> request, Dictionary<string,object> mesh) {
        var globalSize = RequestedUnmeshedGlobalSize(request);
        if (!globalSize.HasValue) return;
        const string name = "mesh-length-basis.json";
        string digest;
        Require(digests.TryGetValue(name, out digest), "Missing unmeshed curvature mesh evidence: " + name);
        var reading = ReadPinned(bundle.Local(name), digest);
        double scale = request.ContainsKey("mesh_scale") ? Number(request["mesh_scale"], "mesh_scale") : 1;
        Require(scale > 0 && TextField(reading, "schema") == "saved-static-unmeshed-curvature/1" &&
                Close(Number(Field(reading, "nominal_global_size_mm"), "nominal size"), globalSize.Value) &&
                Close(Number(Field(reading, "mesh_scale"), "mesh scale"), scale) &&
                Close(Number(Field(mesh, "scale"), "mesh scale"), scale),
                "Unmeshed curvature mesh evidence differs from the approved nominal size or scale.");
        var actual = ObjectAt(Field(reading, "result"), "unmeshed curvature result");
        double recommended = Number(Field(reading, "native_recommended_minimum_m"), "recommended minimum");
        double maximum = globalSize.Value / 1000 * scale;
        double minimum = recommended * scale;
        // SOLIDWORKS reports the unmeshed state as 0 and the ordinary curvature mesher as 1.
        Require(Number(Field(reading, "source_mesh_state"), "source mesh state") == 0 &&
                Number(Field(reading, "source_mesher"), "source mesher") == 1 &&
                Number(Field(reading, "source_controls"), "source controls") == 0 &&
                Number(Field(mesh, "controls"), "mesh controls") == 0 &&
                Number(Field(actual, "mesher"), "actual mesher") == 1 &&
                SameJson(Field(actual, "quality"), Field(reading, "source_quality")) &&
                Number(Field(actual, "code"), "curvature mesh code") == 0 &&
                object.Equals(Field(actual, "failed"), false) && object.Equals(Field(mesh, "failed"), false),
                "Unmeshed curvature mesh state, mesher, quality, or build status differs.");
        foreach (var key in new[] {"mesher", "quality", "nodes", "elements"})
            Require(SameJson(Field(actual, key), Field(mesh, key)), "Unmeshed curvature mesh inventory differs: " + key);
        Require(minimum > 0 && minimum <= maximum &&
                recommended <= Number(Field(reading, "native_recommended_maximum_m"), "recommended maximum") &&
                Close(Number(Field(actual, "curvature_max_m"), "actual maximum"), maximum) &&
                Close(Number(Field(actual, "curvature_min_m"), "actual minimum"), minimum) &&
                Close(Number(Field(actual, "size_m"), "submitted maximum"), maximum) &&
                Close(Number(Field(actual, "tolerance_m"), "submitted minimum"), minimum) &&
                Close(Number(Field(mesh, "size_m"), "mesh maximum"), maximum) &&
                Close(Number(Field(mesh, "tolerance_m"), "mesh minimum"), minimum),
                "Unmeshed curvature mesh bounds differ from the approved size and native recommendation.");
    }

    static void VerifyArchivedShellTables(Bundle bundle, Dictionary<string,string> digests,
                                          Dictionary<string,object> request, Dictionary<string,object> summary) {
        const string fieldFile = "shell-fields.json";
        Require(digests.ContainsKey(fieldFile), "Missing sealed shell fields.");
        var fields = ReadPinned(bundle.Local(fieldFile), digests[fieldFile]);
        Require(TextField(fields,"schema")=="saved-shell-field-tables/1" &&
                Number(Field(fields,"step"),"step")==1 &&
                TextField(fields,"study")==TextField(summary,"study") &&
                TextField(fields,"configuration")==TextField(summary,"configuration") &&
                SameDigest(TextField(fields,"model_sha256"),digests[TextField(summary,"model")]) &&
                SameDigest(TextField(fields,"cwr_sha256"),digests[TextField(summary,"cwr")]),
                "Shell field tables belong to a different study, step, model or CWR.");
        var live = ObjectAt(Field(fields,"live"),"live shell fields");
        var reopened = ObjectAt(Field(fields,"reopened"),"reopened shell fields");
        Require(SameJson(live,reopened),"Live and reopened shell field digests differ.");
        var required = new List<string>{"nodes.csv","elements.csv","translations.csv","reactions.csv"};
        var requestedComponents = Field(request,"shell_stress_components") as IList;
        Require(requestedComponents!=null,"Expected an array of requested shell stress components.");
        var components = requestedComponents.Cast<object>().Select(Convert.ToString)
            .Concat(new[]{"VON"}).Distinct();
        foreach(var component in components) {
            foreach(var side in new[]{"top","bottom"}) required.Add("stress-"+side+"-"+component+".csv");
        }
        Require(required.All(live.ContainsKey),"A requested shell table is absent.");
        foreach(var table in live) {
            Require(Path.GetFileName(table.Key)==table.Key,"Invalid shell table path.");
            foreach(var stage in new[]{"live-fields/","reopened-fields/"}) {
                string digest;
                Require(digests.TryGetValue(stage+table.Key,out digest) && SameDigest(digest,table.Value as string),
                        "Shell field table is missing or differs from its recorded digest: "+stage+table.Key);
            }
        }
        object identical;
        if (fields.TryGetValue("identical_signed_stress_components", out identical)) {
            var reported = identical as IList;
            var expected = IdenticalSignedShellStressComponents(components, name => reopened[name] as string);
            Require(reported != null && reported.Cast<object>().SequenceEqual(expected.Cast<object>()),
                    "Identical signed shell stress components disagree with the reopened field digests.");
        }
    }

    static Dictionary<string,object> ActiveSavedScenarioPressureBoundary(Dictionary<string,object> definition, string file) {
        var boundaries = Field(definition,"boundaries") as IList;
        Require(boundaries != null, "Missing scenario boundaries in " + file + ".");
        var pressures = boundaries.Cast<object>().Select(row => ObjectAt(row,"shell boundary"))
            .Where(row => Number(Field(row,"type_code"),"boundary type") == 1 &&
                          Number(Field(row,"state"),"boundary state") == 0).ToArray();
        Require(pressures.Length == 1, "Expected one active scenario pressure in " + file + ".");
        return pressures[0];
    }

    static void VerifySavedShellScenario(Bundle bundle, Dictionary<string,string> digests,
                                         Dictionary<string,object> scenario, Dictionary<string,object> definition) {
        const string originalFile = "definition-original.json";
        const string reopenedFile = "definition-reopened.json";
        const string sourceFile = "scenario-source-pressure.json";
        foreach (var file in new[]{originalFile,reopenedFile,sourceFile})
            Require(digests.ContainsKey(file), "Missing scenario evidence: " + file);
        Keys(scenario,"thickness_mm pressure_psi");
        double thickness = Number(Field(scenario,"thickness_mm"),"thickness_mm");
        double magnitude = Number(Field(scenario,"pressure_psi"),"pressure_psi");
        Require(thickness > 0 && magnitude > 0, "Approved scenario thickness and pressure must be positive.");

        var sourceData = ReadPinned(bundle.Local(sourceFile),digests[sourceFile]);
        var sourcePressure = ObjectAt(Field(sourceData,"parameters"),"source pressure");
        var original = ReadPinned(bundle.Local(originalFile),digests[originalFile]);
        var originalBoundary = ActiveSavedScenarioPressureBoundary(original,originalFile);
        object originalParameters;
        Require(originalBoundary.TryGetValue("parameters",out originalParameters),"Missing pressure parameters in " + originalFile + ".");
        if (originalParameters == null) {
            var closeCode = Field(sourceData,"close_code");
            Require(closeCode is int && (int)closeCode != 0 &&
                    object.Equals(Field(originalBoundary,"detail_error"),"Close saved pressure readback returned " + closeCode),
                    "Scenario source pressure readback does not explain " + originalFile + ".");
        } else {
            Require(SameJson(sourcePressure,originalParameters),"Scenario source pressure disagrees with " + originalFile + ".");
        }
        var reverse = Field(sourcePressure,"reverse_direction");
        int sign = Math.Sign(Number(Field(sourcePressure,"value"),"source pressure"));
        Require(reverse is bool && sign != 0,"Source pressure direction is unreadable.");
        double signedPressure = sign * magnitude;

        foreach (var file in new[]{"scenario.json","scenario-saved.json","scenario-reopened.json"}) {
            Require(digests.ContainsKey(file),"Missing scenario readback: " + file);
            var readback = ReadPinned(bundle.Local(file),digests[file]);
            Require(Close(Number(Field(readback,"thickness_mm"),"thickness_mm"),thickness) &&
                    Close(Number(Field(readback,"pressure_psi"),"pressure_psi"),magnitude),
                    "Scenario thickness or pressure magnitude differs in " + file + ".");
            double actualSigned = Number(Field(readback,"pressure_psi_signed"),"signed pressure");
            Require(Math.Sign(actualSigned) == sign && Close(actualSigned,signedPressure) &&
                    object.Equals(Field(readback,"pressure_reverse_direction"),reverse),
                    "Scenario signed pressure or direction differs in " + file + ".");
        }

        foreach (var file in new[]{"definition.json",reopenedFile}) {
            var current = file == "definition.json" ? definition : ReadPinned(bundle.Local(file),digests[file]);
            var boundary = ActiveSavedScenarioPressureBoundary(current,file);
            var pressure = ObjectAt(Field(boundary,"parameters"),"pressure parameters");
            double actualSigned = Number(Field(pressure,"value"),"defined pressure");
            Require(TextField(pressure,"unit") == "swsStrengthUnitPSI" &&
                    Math.Sign(actualSigned) == sign && Close(actualSigned,signedPressure) &&
                    object.Equals(Field(pressure,"reverse_direction"),reverse),
                    "Scenario signed pressure or direction differs in " + file + ".");
        }
    }

    static void VerifySavedManifest(Dictionary<string,object> manifest,Bundle bundle,string approvedRequest,
                                    Dictionary<string,object> request,string remotePath,string remoteSha) {
        var rows=Field(manifest,"files") as IList;
        Require(rows!=null,"Missing saved-study inventory.");
        var digests=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        foreach(var raw in rows) {
            var row=ObjectAt(raw,"file");
            var relative=TextField(row,"path");
            var path=bundle.Local(relative);
            var digest=TextField(row,"sha256");
            Require(File.Exists(path) && new FileInfo(path).Length==Number(Field(row,"length"),"length")
                && SameDigest(Hash(path),digest),"Missing or changed saved-study evidence: "+relative);
            digests.Add(relative,digest);
        }
        foreach(var name in new[]{"request.json","definition.json","mesh.json","solver.json","live.json","reopened.json","rerun.json"})
            Require(digests.ContainsKey(name),"Omitted saved-study evidence: "+name);
        Require(SameDigest(Hash(approvedRequest),digests["request.json"]),"Approved rerun request differs.");
        var summary=ReadPinned(bundle.Local("rerun.json"),digests["rerun.json"]);
        var source=TextField(request,"model");
        var inputHash=TextField(summary,"source_sha256");
        Require(Path.IsPathRooted(source) && SameDigest(Hash(source),inputHash),"Approved source model differs.");
        if(request.ContainsKey("model_sha256"))
            Require(SameDigest(TextField(request,"model_sha256"),inputHash),"Source differs from the pinned request.");
        var definition=ReadPinned(bundle.Local("definition.json"),digests["definition.json"]);
        foreach(var key in new[]{"configuration","study"}) {
            string identity=TextField(summary,key);
            Require(TextField(definition,key)==identity,"Saved-study definition disagrees with summary: "+key);
            if (!request.ContainsKey(key)) continue;
            string approved = TextField(request,key);
            if (key=="study" && request.ContainsKey("scenario")) {
                Require(TextField(summary,"source_study")==approved,"Scenario source study differs.");
                VerifySavedShellScenario(bundle,digests,ObjectAt(Field(request,"scenario"),"scenario"),definition);
                approved += " - Scenario";
            }
            Require(approved==identity,"Saved-study identity differs: "+key);
        }
        foreach(var key in new[]{"model","cwr"})
            Require(digests.ContainsKey(TextField(summary,key)),"Missing native artifact: "+key);
        Require(Path.GetExtension(TextField(summary,"model")).Equals(".sldprt",StringComparison.OrdinalIgnoreCase)
            && Path.GetExtension(TextField(summary,"cwr")).Equals(".cwr",StringComparison.OrdinalIgnoreCase),"Invalid native artifact types.");
        var live=ReadPinned(bundle.Local("live.json"),digests["live.json"]);
        var reopened=ReadPinned(bundle.Local("reopened.json"),digests["reopened.json"]);
        var mesh=ReadPinned(bundle.Local("mesh.json"),digests["mesh.json"]);
        var solver=ReadPinned(bundle.Local("solver.json"),digests["solver.json"]);
        Require(Number(Field(mesh,"code"),"mesh code")==0 && Number(Field(solver,"code"),"solver code")==0,"Native solve did not succeed.");
        VerifyUnmeshedCurvatureMesh(bundle, digests, request, mesh);
        foreach(var key in new[]{"nodes","elements"})
            Require(Number(Field(mesh,key),key)>0 && SameJson(mesh[key],Field(live,key)) && SameJson(mesh[key],Field(reopened,key)),"Mesh readback differs: "+key);
        foreach(var key in new[]{"ures_max_mm","von_nodal_max_MPa"}) {
            var a=ObjectAt(Field(live,key),key);
            var b=ObjectAt(Field(reopened,key),key);
            NumberArray(Field(a,"xyz_m"),"live coordinates",3);
            NumberArray(Field(b,"xyz_m"),"reopened coordinates",3);
            var xyzA=((IList)a["xyz_m"]).Cast<object>().Select(Convert.ToDouble);
            var xyzB=((IList)b["xyz_m"]).Cast<object>().Select(Convert.ToDouble);
            Require(SameJson(Field(a,"node"),Field(b,"node")) && Close(Number(Field(a,"value"),key),Number(Field(b,"value"),key))
                && xyzA.Zip(xyzB,Close).All(equal=>equal),"Saved maximum differs after reopen: "+key);
        }
        Require(object.Equals(Field(summary,"reopen_matched"),true) && SameJson(Field(summary,"reopened"),reopened),
            "Saved-study readback differs from summary.");
        bool? supportMatch=null;
        bool shell = request.ContainsKey("shell_stress_components");
        if (shell) VerifyArchivedShellTables(bundle,digests,request,summary);
        else if(live.ContainsKey("support_reactions") || reopened.ContainsKey("support_reactions") || summary.ContainsKey("support_reopen_matched")) {
            supportMatch=SameSupportForces(ReadSupportForces(live),ReadSupportForces(reopened));
            object claim;
            Require(summary.TryGetValue("support_reopen_matched",out claim) && object.Equals(claim,supportMatch),
                "support_reopen_matched conflicts with the live and reopened support forces.");
        }
        VerifySavedDisplacementComponent(bundle, digests, summary, RequestedDisplacementComponent(request));
        string listingPath=SolverListingPath(TextField(summary,"cwr")), listingDigest;
        digests.TryGetValue(listingPath,out listingDigest);
        var remoteEvidence=remotePath=="-" ? null :
            CheckRemoteLoadEvidence(remotePath,remoteSha,digests,summary,definition,reopened,supportMatch);
        var listing=CheckSavedListing(bundle.Local(listingPath),listingPath,listingDigest,mesh,reopened,
                                     RequestedListingSolver(request),remoteEvidence!=null,shell);
        Console.WriteLine(Json.Serialize(new {ok=true,files=digests.Count,source_sha256=inputHash,study=summary["study"],
            support_reopen_matched=supportMatch,solver_listing=listing,remote_load_evidence=remoteEvidence,reopened}));
    }
    static bool Verify(Dictionary<string,object> seal,Bundle bundle,Dictionary<string,object> source) {
        Require(TextField(seal,"kind")=="static_run_seal" && Number(Field(seal,"schema_version"),"schema_version")==1,"Unsupported seal version.");
        var refs=ObjectAt(Field(seal,"files"),"files");
        var checks=new List<object>();
        bool valid=true;
        var allowed=ObjectAt(Field(source,"inputs"),"approved inputs");
        var declared=ObjectAt(Field(seal,"inputs"),"sealed inputs");
        foreach(string role in allowed.Keys.Union(declared.Keys).OrderBy(k=>k)) {
            string error=null;
            try {
                Require(allowed.ContainsKey(role) && declared.ContainsKey(role),"unapproved or omitted input");
                var input=ObjectAt(allowed[role],role); var fp=ObjectAt(declared[role],role);
                var file=TextField(input,"path"); var hash=TextField(fp,"sha256");
                Require(Path.IsPathRooted(file) && SameDigest(TextField(input,"sha256"),hash) &&
                    File.Exists(file) && new FileInfo(file).Length==Number(Field(fp,"bytes"),"bytes") &&
                    SameDigest(Hash(file),hash),"unapproved path, byte count or SHA-256 mismatch");
            } catch(Exception ex) { error=ex.Message; valid=false; }
            checks.Add(new {input=role,ok=error==null,error=error});
        }
        foreach(var item in refs) {
            string error=null;
            try {
                var fp=ObjectAt(item.Value,item.Key);
                var file=bundle.Local(item.Key);
                Require(File.Exists(file) && new FileInfo(file).Length==Number(Field(fp,"bytes"),"bytes") &&
                        SameDigest(Hash(file),TextField(fp,"sha256")),"missing file, byte count or SHA-256 mismatch");
            } catch(Exception ex) { error=ex.Message; valid=false; }
            checks.Add(new {path=item.Key,ok=error==null,error=error});
        }
        string mismatch=null;
        if(valid) {
            try {
                var rebuilt=BuildSeal(bundle,TextField(seal,"summary"),TextField(seal,"inspection"),seal["provenance"] as string,source,true);
                var values=ObjectAt(Json.DeserializeObject(Json.Serialize(rebuilt)),"rebuilt");
                foreach(var item in values)
                    Require(seal.ContainsKey(item.Key) && SameJson(seal[item.Key],item.Value),"Sealed field differs: "+item.Key);
                Require(values.Count==seal.Count,"Unexpected sealed fields.");
            } catch(Exception ex) { mismatch=ex.Message; valid=false; }
        }
        Console.WriteLine(Json.Serialize(new {ok=valid,files=checks,error=mismatch}));
        return valid;
    }
}
