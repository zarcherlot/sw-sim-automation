using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;

public partial class StaticRunner {
    static double Quantity(Dictionary<string,object> parent,string key,Dictionary<string,double> units) {
        var q=ObjectAt(Field(parent,key),key);
        Keys(q,"value unit");
        string unit=TextField(q,"unit"); double scale;
        Require(units.TryGetValue(unit,out scale),key+": unsupported unit "+unit);
        return Number(Field(q,"value"),key)*scale;
    }
    static Dictionary<string,object> MatchFace(Dictionary<string,object> spec,string key,Dictionary<string,object> body) {
        var rule=ObjectAt(Field(spec,key),key);
        if (rule.ContainsKey("face_ids")) {
            var ids = FaceIds(rule,key);
            var inspected = ((IList)Field(body,"faces")).Cast<object>().Select(item => ObjectAt(item,"face")).ToArray();
            var geometry = ids.Select(id => {
                var matches = inspected.Where(f => f.ContainsKey("face_id") && object.Equals(f["face_id"],id)).ToArray();
                Require(matches.Length == 1,key+": a CAD face ID did not uniquely match the inspection.");
                return matches[0];
            }).ToArray();
            return new Dictionary<string,object>{{"face_ids",ids},{"geometry",geometry}};
        }
        Keys(rule,"axis","side at_mm");
        string axis=TextField(rule,"axis");
        int a=Axis(axis);
        var box=Json.ConvertToType<double[]>(Field(body,body.ContainsKey("extents_m")?"extents_m":"box_m"));
        Require(box.Length==6 && box.All(Finite),"inspection: invalid body box.");
        string side=rule.ContainsKey("side")?TextField(rule,"side"):null;
        if(rule.ContainsKey("at_mm")) {
            double at=Number(rule["at_mm"],key+".at_mm")/1000;
            bool atMin=Math.Abs(at-box[a])<1e-8, atMax=Math.Abs(at-box[a+3])<1e-8;
            Require(atMin!=atMax,key+": coordinate does not select a unique body extreme.");
            var fromCoordinate=atMin?"min":"max";
            Require(side==null || side==fromCoordinate,key+": side conflicts with coordinate.");
            side=fromCoordinate;
        }
        Require(side=="min" || side=="max",key+": specify side or at_mm.");
        var faces=(IList)Field(body,"faces");
        int sign=side=="max"?1:-1;
        double coordinate=box[a+(sign>0?3:0)];
        var candidates=new List<object>();
        foreach(var item in faces) {
            var f=ObjectAt(item,"face");
            if(!object.Equals(Field(f,"planar"),true)) continue;
            var normal=Json.ConvertToType<double[]>(Field(f,"normal"));
            if(normal.Length!=3 || sign*normal[a]<=1-1e-8) continue;
            bool atPlane;
            if(f.ContainsKey("plane_point_m")) {
                var point=Json.ConvertToType<double[]>(Field(f,"plane_point_m"));
                atPlane=point.Length==3 && Math.Abs(point[a]-coordinate)<1e-8;
            } else {
                // The original inspect format recorded only the planar face's bounding box.
                var bounds=Json.ConvertToType<double[]>(Field(f,"box_m"));
                atPlane=bounds.Length==6 && Math.Abs(coordinate-bounds[a])<1e-8 && Math.Abs(coordinate-bounds[a+3])<1e-8;
            }
            if(atPlane) candidates.Add(f);
        }
        Require(candidates.Count==1,key+": "+candidates.Count+" matching planar faces.");
        return new Dictionary<string,object> {{"axis",axis},{"side",side},{"coordinate_m",coordinate},{"geometry",candidates[0]}};
    }
    static Dictionary<string,object> FingerprintedInput(string path) {
        Require(Path.IsPathRooted(path),"Source paths must be absolute: "+path);
        return new Dictionary<string,object> {{"path",Path.GetFullPath(path)},{"sha256",Hash(path)}};
    }
    static void CreatePlan(string file,string inspectionFile,string destination) {
        string specDigest=Hash(file), inspectionDigest=Hash(inspectionFile);
        var spec=ReadObject(file); var inspection=ReadObject(inspectionFile);
        Keys(spec,"source_ref material fixed_face response_face gravity_m_s2 component extreme mesh_mm mesh_rel_tol balance_rel_tol value_mode",
             "configuration documents direction");
        var inputs=new Dictionary<string,object>();
        var model=FingerprintedInput(TextField(inspection,"model"));
        Require(SameDigest((string)model["sha256"],TextField(inspection,"sha256")),"Model changed since inspection.");
        inputs.Add("model",model);
        var documents=spec.ContainsKey("documents")?ObjectAt(spec["documents"],"documents"):new Dictionary<string,object>();
        foreach(var doc in documents) {
            Require(doc.Key!="model" && !string.IsNullOrWhiteSpace(doc.Key) && doc.Value is string,"Invalid source document role/path.");
            inputs.Add(doc.Key,FingerprintedInput((string)doc.Value));
        }
        string configuration=TextField(inspection,"configuration");
        var configurations=Json.ConvertToType<string[]>(Field(inspection,"configurations"));
        Require(configurations.Contains(configuration),"Inspected configuration is not available.");
        Require(configurations.Length==1 || spec.ContainsKey("configuration"),"Specify the target configuration for a multi-configuration model.");
        if(spec.ContainsKey("configuration")) Require(TextField(spec,"configuration")==configuration,"Inspect the requested active configuration first.");
        var studies=(IList)Field(inspection,"studies");
        var bodies=(IList)Field(inspection,"bodies");
        Require(studies.Count==0 && bodies.Count==1,"New-study plan requires zero studies and one solid.");
        var body=ObjectAt(bodies[0],"body");
        var fixedFace=MatchFace(spec,"fixed_face",body);
        var responseFace=MatchFace(spec,"response_face",body);
        Require(!SameJson(fixedFace,responseFace),"fixed_face and response_face coincide.");
        bool explicitIds = fixedFace.ContainsKey("face_ids") || responseFace.ContainsKey("face_ids");
        if (explicitIds) {
            var selected = new[]{fixedFace,responseFace}.Select(f => f.ContainsKey("face_ids")
                ? (string[])f["face_ids"] : new[]{TextField(ObjectAt(f["geometry"],"face"),"face_id")}).ToArray();
            Require(!selected[0].Intersect(selected[1],StringComparer.Ordinal).Any(),
                    "Fixed and measurement regions select the same CAD face.");
        }
        var material=ObjectAt(Field(spec,"material"),"material");
        Keys(material,"name young_modulus poisson density");
        var youngUnits=new Dictionary<string,double>{{"Pa",1},{"MPa",1e6},{"GPa",1e9}};
        var densityUnits=new Dictionary<string,double>{{"kg/m3",1},{"g/cm3",1000}};
        var request=new Dictionary<string,object> {{"model",model["path"]},{"configuration",configuration},
            {"material",new Dictionary<string,object>{{"name",TextField(material,"name")},{"young_pa",Quantity(material,"young_modulus",youngUnits)},
                {"poisson",Number(Field(material,"poisson"),"poisson")},{"density_kg_m3",Quantity(material,"density",densityUnits)}}}};
        foreach (var selection in new[]{Tuple.Create("fixed_face",fixedFace),Tuple.Create("response_face",responseFace)})
            request.Add(selection.Item1,selection.Item2.ContainsKey("face_ids")
                ? new Dictionary<string,object>{{"face_ids",selection.Item2["face_ids"]}}
                : new Dictionary<string,object>{{"axis",selection.Item2["axis"]},{"side",selection.Item2["side"]}});
        if (explicitIds) request.Add("model_sha256",model["sha256"]);
        if (spec.ContainsKey("direction")) request.Add("direction",spec["direction"]);
        foreach(var key in new[]{"gravity_m_s2","component","extreme","mesh_mm","mesh_rel_tol","balance_rel_tol"})
            request.Add(key,spec[key]);
        var r=ReadRequest(request);
        string mode=ValueMode(spec,r.extreme);
        string sourceRef=TextField(spec,"source_ref");
        Require(SameDigest(Hash(file),specDigest) && SameDigest(Hash(inspectionFile),inspectionDigest),"Planning inputs changed.");
        string stage=destination+"."+Guid.NewGuid().ToString("N")+".tmp";
        Directory.CreateDirectory(stage);
        try {
            var output=Path.Combine(stage,"plan.json");
            Write(output,request);
            var provenance=new {kind="static_plan",schema_version=1,source_ref=sourceRef,spec_sha256=specDigest,
                inspection_sha256=inspectionDigest,request_sha256=Hash(output),inputs=inputs,value_mode=mode,original_spec=spec,
                matched_faces=new {fixed_face=fixedFace,response_face=responseFace}};
            Write(Path.Combine(stage,"provenance.json"),provenance);
            Directory.Move(stage,destination);
            Console.WriteLine(Json.Serialize(new {plan=Path.Combine(destination,"plan.json"),provenance=Path.Combine(destination,"provenance.json"),
                request_sha256=provenance.request_sha256}));
        } finally {
            if(Directory.Exists(stage)) {
                File.Delete(Path.Combine(stage,"plan.json")); File.Delete(Path.Combine(stage,"provenance.json")); Directory.Delete(stage);
            }
        }
    }
}
