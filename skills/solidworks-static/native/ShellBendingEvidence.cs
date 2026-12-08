using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;

public partial class StaticRunner {
    sealed class BendingRunEvidence {
        public ShellBendingRequest request;
        public string requestHash;
        public ShellBendingGates gates;
        public List<object> levels=new List<object>();
    }

    static void CheckBendingRegionRecord(Dictionary<string,object> rule, object value) {
        var bound=ObjectAt(value,"bound free edge region");
        foreach(string key in rule.ContainsKey("edge_ids")?new[]{"kind","edge_ids"}:new[]{"kind","axis","coordinate_mm","band_mm"})
            Require(SameJson(Field(bound,key),rule[key]),"Bound shell region differs: "+key);
        var edges=Field(bound,"edges") as IList;
        Require(edges!=null && SameJson(edges.Count,rule["expected_edge_count"]) && SameJson(edges.Count,Field(bound,"edge_count")),
                "Bound shell edge count differs.");
        double length=0;
        foreach(var entry in edges) {
            var edge=ObjectAt(entry,"bound edge");
            double l=Number(Field(edge,"length_mm"),"edge.length_mm");
            Require(l>0,"Bound shell edge length must be positive.");
            length+=l;
            foreach(string key in new[]{"start_m","mid_parameter_m","end_m"}) NumberArray(Field(edge,key),key,3);
        }
        Require(Close(length,Number(Field(bound,"length_mm"),"bound length")) &&
                Math.Abs(length-Number(rule["expected_length_mm"],"expected length"))<=Number(rule["length_tol_mm"],"length tolerance"),
                "Bound shell edge length differs.");
    }

    static void CheckBendingDefinition(Dictionary<string,object> definition, Dictionary<string,object> request) {
        foreach(string key in new[]{"configuration","analysis_type","midsurface_source","thickness_mm","thickness_source",
                     "material","connections","load_step","result_step"})
            Require(SameJson(Field(definition,key),request[key]),"Native shell definition differs: "+key);
        var metric=ObjectAt(Field(definition,"metric"),"native shell metric");
        var approvedMetric=ObjectAt(request["metric"],"approved shell metric");
        Require(metric.Count==approvedMetric.Count && approvedMetric.All(x=>metric.ContainsKey(x.Key) &&
                (x.Key=="direction"?BendingVectorMatches(metric[x.Key],x.Value):SameJson(metric[x.Key],x.Value))),
                "Native shell definition differs: metric");
        Require(TextField(definition,"study")==ShellBendingStudy && TextField(definition,"offset")=="middle" &&
                TextField(definition,"formulation")=="thin" && object.Equals(Field(definition,"native_analysis_type"),0),
                "Invalid native shell study or formulation.");
        foreach(string key in new[]{"large_displacement","soft_spring","inertial_relief"})
            Require(object.Equals(Field(definition,key),false),"Unsupported shell option: "+key);
        var actual=Field(definition,"restraints") as IList;
        var expected=(IList)request["restraints"];
        Require(actual!=null && actual.Count==expected.Count,"Native shell restraint count differs.");
        for(int i=0;i<expected.Count;i++) {
            var restraint=ObjectAt(actual[i],"native restraint");
            var rule=ObjectAt(expected[i],"requested restraint");
            bool fixedAll=TextField(rule,"kind")=="fixed";
            var dofs=fixedAll?ShellTranslationDofs.Concat(ShellRotationDofs).ToArray():ShellTranslationDofs;
            Require(SameJson(Field(restraint,"kind"),rule["kind"]) && TextField(restraint,"frame")=="model_global" &&
                    object.Equals(Field(restraint,"native_type"),fixedAll?0:1) &&
                    SameJson(Field(restraint,"constrained_dofs"),dofs) &&
                    SameJson(Field(restraint,"free_dofs"),fixedAll?new string[0]:ShellRotationDofs),
                    "Native shell support degrees of freedom differ.");
            CheckBendingRegionRecord(ObjectAt(rule["region"],"support rule"),Field(restraint,"region"));
        }
        var load=ObjectAt(Field(definition,"load"),"native load");
        var loadRule=ObjectAt(request["load"],"requested load");
        foreach(string key in new[]{"kind","frame","distribution"})
            Require(SameJson(Field(load,key),loadRule[key]),"Native shell force differs: "+key);
        Require(BendingVectorMatches(Field(load,"force_N"),loadRule["force_N"]),"Native shell force vector differs.");
        Require(object.Equals(Field(load,"native_type"),0),"Native selected-direction force type differs.");
        TextField(load,"reference_plane");
        var loadRegion=ObjectAt(Field(load,"region"),"native force region");
        CheckBendingRegionRecord(ObjectAt(loadRule["region"],"load rule"),loadRegion);
        Require(object.Equals(Field(ObjectAt(((IList)loadRegion["edges"])[0],"loaded edge"),"straight"),true),
                "The bound load edge was not verified straight.");
        CheckBendingRegionRecord(ObjectAt(ObjectAt(request["metric"],"metric")["region"],"metric region"),Field(definition,"probe_region"));
    }

    static bool BendingVectorMatches(object actual,object expected) {
        NumberArray(actual,"actual shell vector",3);
        NumberArray(expected,"approved shell vector",3);
        return ((IList)actual).Cast<object>().Zip(((IList)expected).Cast<object>(),
            (value,target)=>Close(Number(value,"component"),Number(target,"component"))).All(x=>x);
    }

    static bool BendingProbePosition(ShellBendingFields reading, ShellEdgeRegion rule, object region) {
        if(rule.edge_ids==null)
            return Math.Abs(1000*reading.xyz_m[Axis(rule.axis)]-rule.coordinate_mm)<=rule.band_mm+1e-5;
        if(reading.node_method!="native associations of approved CAD edges") return false;
        var edges=((IList)Field(ObjectAt(region,"probe region"),"edges")).Cast<object>()
            .Select(item=>ObjectAt(item,"probe edge")).ToArray();
        if(edges.Any(edge=>!object.Equals(Field(edge,"straight"),true))) return true;
        return edges.Any(edge=>{
            var start=((IList)Field(edge,"start_m")).Cast<object>().Select(value=>Number(value,"edge start")).ToArray();
            var end=((IList)Field(edge,"end_m")).Cast<object>().Select(value=>Number(value,"edge end")).ToArray();
            var span=end.Zip(start,(b,a)=>b-a).ToArray();
            var delta=reading.xyz_m.Zip(start,(p,a)=>p-a).ToArray();
            double squaredLength=span.Sum(value=>value*value);
            if(squaredLength<=0) return false;
            double fraction=Math.Min(1.0,Math.Max(0.0,span.Zip(delta,(d,v)=>d*v).Sum()/squaredLength));
            return Norm(span.Zip(delta,(d,v)=>v-fraction*d).ToArray())<=1e-7;
        });
    }

    static BendingRunEvidence ReadBendingRun(Bundle bundle, string summaryFile, bool relocated) {
        var summary=bundle.ReadRecord(summaryFile);
        Require(TextField(summary,"kind")==ShellBendingKind && object.Equals(Field(summary,"schema_version"),1) &&
                TextField(summary,"engineering_requirement")=="not_specified","Unsupported shell bending summary.");
        string prefix=summaryFile.Substring(0,summaryFile.LastIndexOf('/')+1);
        string requestPath=prefix+"request.json";
        var requestRaw=bundle.ReadRecord(requestPath);
        var request=ReadShellBendingRequest(requestRaw);
        var data=new BendingRunEvidence {request=request,requestHash=bundle.files[requestPath].sha256};
        Require(SameDigest(TextField(summary,"request_sha256"),data.requestHash) &&
                SameDigest(TextField(summary,"input_sha256"),request.model_sha256),"Shell summary and frozen request differ.");
        var count=Field(summary,"level_count");
        Require(count is int && (int)count>=2 && (int)count<=request.mesh_mm.Length,"Invalid completed shell level count.");
        var levels=new List<ShellBendingLevel>();
        string originalRoot=null;
        Dictionary<string,object> firstDefinition=null;
        for(int i=0;i<(int)count;i++) {
            Require(data.gates==null || !data.gates.valid,"Unexpected shell level after the first passing pair.");
            string folder=prefix+"level-"+(i+1), record=folder+"/level.json";
            var raw=bundle.ReadRecord(record);
            var row=Json.ConvertToType<ShellBendingLevel>(raw);
            Require(TextField(raw,"kind")==ShellBendingLevelKind && object.Equals(Field(raw,"solver_code"),0) &&
                    row.nodes>0 && row.elements>0 && row.mesh_quality==1 && row.element_size_mm==request.mesh_mm[i] &&
                    SameDigest(row.request_sha256,data.requestHash) && SameDigest(row.input_sha256,request.model_sha256) &&
                    BendingVectorMatches(Field(raw,"applied_force_N"),ObjectAt(requestRaw["load"],"load")["force_N"]),
                    record+": request, mesh or solve differs.");
            string model=LevelFile(bundle,folder,row.model,".sldprt",relocated);
            string cwr=LevelFile(bundle,folder,row.cwr,".cwr",relocated);
            foreach(var location in new[]{new[]{row.model,model},new[]{row.cwr,cwr}}) {
                string path=Path.GetFullPath(location[0]);
                string sourceRoot=path.Substring(0,path.Length-location[1].Length);
                if(originalRoot==null) originalRoot=sourceRoot;
                Require(string.Equals(originalRoot,sourceRoot,StringComparison.OrdinalIgnoreCase),record+": mixed original run roots.");
            }
            bundle.Attach(model); bundle.Attach(cwr);
            Require(bundle.files[model].bytes>0 && bundle.files[cwr].bytes>0 &&
                    SameDigest(row.model_sha256,bundle.files[model].sha256) && SameDigest(row.cwr_sha256,bundle.files[cwr].sha256),
                    record+": native model or CWR fingerprint differs.");
            string definitionFile=folder+"/definition.json";
            var definition=bundle.ReadRecord(definitionFile);
            Require(SameDigest(row.definition_sha256,bundle.files[definitionFile].sha256),record+": native definition fingerprint differs.");
            CheckBendingDefinition(definition,requestRaw);
            if(firstDefinition==null) firstDefinition=definition;
            Require(SameJson(firstDefinition,definition),record+": physical definition changed between mesh levels.");
            var mesh=bundle.ReadRecord(folder+"/mesh.json");
            foreach(string key in new[]{"nodes","elements","mesh_quality","element_size_mm"})
                Require(SameJson(Field(mesh,key),Field(raw,key)),record+": mesh record differs: "+key);
            Require(!SameDigest(mesh["mesh_only_cwr_sha256"] as string,row.cwr_sha256),record+": CWR did not change after mesh.");
            Require(SameJson(bundle.ReadRecord(folder+"/live.json"),Field(raw,"live")) && row.live!=null && row.reopened!=null &&
                    row.reopened.node>0 && row.reopened.region_nodes>0 && row.reopened.support_nodes>0 &&
                    SameBendingReading(row.live,row.reopened),record+": live or reopened field differs.");
            var reading=row.reopened;
            Require(Close(reading.value_mm,reading.u_mm.Zip(BendingMetricDirection(request.metric),(v,d)=>v*d).Sum()) &&
                    BendingProbePosition(reading,request.metric.region,Field(definition,"probe_region")) &&
                    reading.max_support_translation_mm>=0 && reading.max_support_translation_mm<=1e-7+1e-6*reading.global_ures_mm.value,
                    record+": bad signed component, probe position or support translations.");
            Require(Close(row.force_residual_ratio,ForceRatio(reading.reaction_N,request.load.force_N)),record+": force residual changed.");
            string outPath=folder+"/"+SolverListingPath(cwr);
            if(File.Exists(bundle.Local(outPath))) bundle.Attach(outPath);
            data.levels.Add(new {record,model,cwr,definition=definitionFile});
            levels.Add(row);
            data.gates=ReplayShellBending(request,levels);
        }
        Require((data.gates.valid || levels.Count==request.mesh_mm.Length) &&
                SameJson(Field(summary,"gates"),Json.DeserializeObject(Json.Serialize(data.gates))),
                "Shell bending numerical gates or stopping point disagree.");
        return data;
    }

    static object BuildBendingSeal(Bundle bundle, string summary, Dictionary<string,object> approval, bool relocated) {
        Keys(approval,"inputs value_mode");
        Require(TextField(approval,"value_mode")=="signed","Shell bending seals require signed value_mode.");
        var data=ReadBendingRun(bundle,summary,relocated);
        var inputRefs=ObjectAt(Field(approval,"inputs"),"approved shell inputs");
        var inputs=ApprovedFingerprints(inputRefs);
        Require(inputs.ContainsKey("model") && SameDigest(inputs["model"].sha256,data.request.model_sha256) &&
                inputs.ContainsKey("request") && SameDigest(inputs["request"].sha256,data.requestHash),
                "Approve both the source model and the exact solve request for shell bending.");
        Require(relocated || SamePath(TextField(ObjectAt(inputRefs["model"],"model"),"path"),data.request.model),
                "The requested shell model path is outside the approved inputs.");
        return new {kind=ShellBendingSealKind,schema_version=1,summary,inputs,files=bundle.files,levels=data.levels,gates=data.gates};
    }
}
