using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Web.Script.Serialization;

public class FaceRule { public string axis, side; public string[] face_ids; }
public class MaterialInput { public string name; public double young_pa, poisson, density_kg_m3; }
public class Request {
    public string model, model_sha256, configuration, component, extreme;
    public FaceRule fixed_face, response_face;
    public MaterialInput material;
    public double[] gravity_m_s2, mesh_mm, direction;
    public double mesh_rel_tol, balance_rel_tol;
}
public class Measurement {
    public int node, face_nodes;
    public double value_mm;
    public double[] node_xyz_m, reaction_N;
}
public class Level {
    public string study, model, cwr, cwr_sha256;
    public string input_sha256, request_sha256, model_sha256;
    public double element_size_mm, volume_m3, force_residual_ratio;
    public int nodes, elements, solver_code, mesh_quality;
    public bool large_displacement, soft_spring, inertial_relief;
    public double[] fixed_box_m, response_box_m, body_force_N, gravity_m_s2;
    public string[] fixed_face_ids, response_face_ids;
    public double fixed_area_m2, response_area_m2;
    public MaterialInput material_readback;
    public Measurement live, reopened;
}

public class GateResult {
    public bool valid;
    public double? mesh_relative_change;
    public string stop_reason;
    public string compliance = "not_requested";
    public List<object> checks = new List<object>();
}

// Compiled into both entry points. None of these routines require SOLIDWORKS.
public partial class StaticRunner {
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 16 * 1024 * 1024 };
    static void Require(bool ok, string message) {
        if (!ok) throw new InvalidDataException(message);
    }
    static bool Finite(double x) { return !double.IsNaN(x) && !double.IsInfinity(x); }
    static double Norm(double[] v) { return Math.Sqrt(v.Sum(x => x*x)); }
    static bool Close(double a, double b) {
        return Finite(a) && Finite(b) && Math.Abs(a-b) <= 1e-12 + 1e-9*Math.Max(Math.Abs(a),Math.Abs(b));
    }
    public sealed class SavedMaximum {
        public int node;
        public double value;
        public double[] xyz_m;
    }
    static bool SameMaximum(SavedMaximum a, SavedMaximum b) {
        return a!=null && b!=null && a.node==b.node && Close(a.value,b.value) &&
            a.xyz_m!=null && b.xyz_m!=null && a.xyz_m.Length==3 && b.xyz_m.Length==3
            && a.xyz_m.Zip(b.xyz_m,Close).All(equal=>equal);
    }
    sealed class SupportReaction {
        public string name, detail;
        public double[] force_N;
    }

    static bool? SameSupportForces(SupportReaction[] live, SupportReaction[] reopened) {
        if (live.Length == 0 || live.Any(r => r.force_N == null) || reopened.Any(r => r.force_N == null))
            return null;
        return live.Length == reopened.Length && live.Zip(reopened, (a, b) =>
            a.name == b.name && a.force_N.Length == 3 && b.force_N.Length == 3 &&
            a.force_N.Zip(b.force_N, Close).All(equal => equal)).All(equal => equal);
    }

    static string RequestedDisplacementComponent(Dictionary<string,object> request) {
        if (!request.ContainsKey("displacement_component")) return null;
        var component = TextField(request, "displacement_component");
        Require(component == "UX" || component == "UY" || component == "UZ",
                "Unsupported displacement_component. Use UX, UY, or UZ.");
        return component;
    }

    static double? RequestedUnmeshedGlobalSize(Dictionary<string,object> request) {
        const string field = "unmeshed_global_size_mm";
        if (!request.ContainsKey(field)) return null;
        double size = Number(request[field], field);
        Require(size > 0, field + " must be positive.");
        Require(!request.ContainsKey("curvature_fallback_min_ratio"),
            field + " is for an existing curvature mesher, whereas curvature_fallback_min_ratio retries a failed standard mesher.");
        return size;
    }

    static int? RequestedListingSolver(Dictionary<string,object> request) {
        if (!request.ContainsKey("equation_solver")) return null;
        switch (TextField(request,"equation_solver")) {
            case "ffeplus": return 2;
            case "intel_direct_sparse": return 5;
            default: throw new InvalidDataException("Unsupported equation_solver. Use ffeplus or intel_direct_sparse.");
        }
    }
    static string Hash(string path) {
        using (var h = SHA256.Create())
        using (var f = new FileStream(path,FileMode.Open,FileAccess.Read,FileShare.ReadWrite))
            return BitConverter.ToString(h.ComputeHash(f)).Replace("-", "").ToLowerInvariant();
    }
    static void Write(string path, object data) {
        var stage = Path.Combine(Path.GetDirectoryName(path) ?? "", Guid.NewGuid().ToString("N") + ".tmp");
        try {
            File.WriteAllText(stage, Json.Serialize(data), new UTF8Encoding(false));
            File.Move(stage, path);
        } finally { if (File.Exists(stage)) File.Delete(stage); }
    }
    static Dictionary<string,object> ObjectAt(object value, string field) {
        var obj = value as Dictionary<string,object>;
        Require(obj != null, field + " must be an object.");
        return obj;
    }
    static bool SameDigest(string a,string b) {
        return a!=null && b!=null && a.Length==64 && a.All(Uri.IsHexDigit) && string.Equals(a,b,StringComparison.OrdinalIgnoreCase);
    }
    static string[] IdenticalSignedShellStressComponents(IEnumerable<string> components,
                                                         Func<string,string> tableDigest) {
        return components.Where(component => component != "VON" &&
            SameDigest(tableDigest("stress-top-" + component + ".csv"),
                       tableDigest("stress-bottom-" + component + ".csv"))).ToArray();
    }
    static string BoundStudyCwr(string resultFolder, string model, string studyName, string archive) {
        Require(!string.IsNullOrWhiteSpace(resultFolder) && Path.IsPathRooted(resultFolder),
                "The reopened study has no absolute result folder.");
        string name = Path.GetFileNameWithoutExtension(model) + "-" + studyName + ".CWR";
        Require(string.Equals(Path.GetFileName(archive), name, StringComparison.OrdinalIgnoreCase),
                "The recorded CWR does not belong to the reopened model and study. Expected " + name);
        return Path.GetFullPath(Path.Combine(resultFolder, name));
    }
    static void VerifyStudyCwr(string active, string archive, string digest) {
        Require(SameDigest(Hash(active), digest), "The reopened study points to a different result database.");
        if (!string.Equals(active, Path.GetFullPath(archive), StringComparison.OrdinalIgnoreCase))
            Require(SameDigest(Hash(archive), digest), "The archived result database differs from the reopened study.");
    }
    static Dictionary<string,object> ReadPinned(string path,string expected) {
        using (var f=File.OpenRead(path))
        using (var h=SHA256.Create()) {
            var digest=BitConverter.ToString(h.ComputeHash(f)).Replace("-","");
            Require(SameDigest(digest,expected),path+": SHA-256 mismatch.");
            f.Position=0;
            using(var reader=new StreamReader(f,Encoding.UTF8,true))
                return ObjectAt(Json.DeserializeObject(reader.ReadToEnd()),path);
        }
    }
    static Dictionary<string,object> ReadObject(string path) {
        try { return ObjectAt(Json.DeserializeObject(File.ReadAllText(path)), path); }
        catch (Exception e) { throw new InvalidDataException(path + ": " + e.Message, e); }
    }
    static object Field(Dictionary<string,object> obj, string key) {
        object value;
        Require(obj.TryGetValue(key,out value) && value != null, "Missing field: " + key);
        return value;
    }
    static string TextField(Dictionary<string,object> obj, string key) {
        var value = Field(obj,key) as string;
        Require(!string.IsNullOrWhiteSpace(value), "Expected nonempty string: " + key);
        return value;
    }
    static bool Numeric(object v) {
        return v is int || v is long || v is decimal || v is double || v is float;
    }
    static double Number(object v, string name) {
        Require(Numeric(v), name + " must be a number.");
        var n = Convert.ToDouble(v,CultureInfo.InvariantCulture);
        Require(Finite(n), name + " must be finite.");
        return n;
    }
    static void NumberArray(object raw,string field,int length) {
        var array=raw as IList;
        Require(array!=null && (length<0 || array.Count==length),field+": invalid array length.");
        foreach(var value in array) Number(value,field);
    }
    static void Keys(Dictionary<string,object> obj, string required, string optional = "") {
        var must = required.Split(new[]{' '},StringSplitOptions.RemoveEmptyEntries);
        var supported = must.Concat(optional.Split(' '));
        foreach (var k in must) Field(obj,k);
        foreach (var k in obj.Keys) Require(supported.Contains(k),"Unsupported field: " + k);
    }
    static bool SameJson(object a, object b) {
        var da = a as Dictionary<string,object>;
        var db = b as Dictionary<string,object>;
        if (da != null && db != null)
            return da.Count == db.Count && da.All(p => db.ContainsKey(p.Key) && SameJson(p.Value,db[p.Key]));
        var aa = a as IList;
        var ab = b as IList;
        if (aa != null && ab != null)
            return aa.Count == ab.Count && Enumerable.Range(0,aa.Count).All(i=>SameJson(aa[i],ab[i]));
        if (Numeric(a) && Numeric(b)) return Convert.ToDouble(a) == Convert.ToDouble(b);
        return object.Equals(a,b);
    }
    static int Axis(string name) {
        int i = Array.IndexOf(new[]{"X","Y","Z"}, name);
        Require(i >= 0, "Axis must be X, Y or Z."); return i;
    }
    static byte[] DecodeCadId(string id) {
        Require(!string.IsNullOrWhiteSpace(id), "A CAD ID must be nonempty.");
        var data = Convert.FromBase64String(id);
        Require(data.Length > 0 && Convert.ToBase64String(data) == id, "A CAD ID must be canonical Base64.");
        return data;
    }
    static string[] CadIds(object value,string key) {
        var entries = value as IList;
        Require(entries != null && entries.Count > 0 && entries.Cast<object>().All(x => x is string),
            key + ": expected an array of CAD IDs.");
        var ids = entries.Cast<string>().ToArray();
        foreach (var id in ids) DecodeCadId(id);
        Require(ids.Distinct(StringComparer.Ordinal).Count() == ids.Length, key + ": repeated CAD IDs.");
        return ids;
    }
    static string[] FaceIds(Dictionary<string,object> selector, string key) {
        Keys(selector, "face_ids");
        return CadIds(selector["face_ids"],key);
    }
    static Request ReadRequest(Dictionary<string,object> fields) {
        Keys(fields,"model material fixed_face response_face gravity_m_s2 component extreme mesh_mm mesh_rel_tol balance_rel_tol",
             "configuration model_sha256 direction");
        foreach (var key in new[]{"fixed_face","response_face"}) {
            var selector = ObjectAt(fields[key],key);
            if (selector.ContainsKey("face_ids")) FaceIds(selector,key);
            else Keys(selector,"axis side");
        }
        if (fields.ContainsKey("direction")) NumberArray(fields["direction"],"direction",3);
        if (fields.ContainsKey("model_sha256")) TextField(fields,"model_sha256");
        var material=ObjectAt(fields["material"],"material");
        Keys(material,"name young_pa poisson density_kg_m3");
        TextField(material,"name"); TextField(fields,"model");
        foreach(var key in new[]{"young_pa","poisson","density_kg_m3"}) Number(material[key],key);
        foreach(var key in new[]{"mesh_rel_tol","balance_rel_tol"}) Number(fields[key],key);
        NumberArray(fields["mesh_mm"],"mesh_mm",-1); NumberArray(fields["gravity_m_s2"],"gravity_m_s2",3);
        if(fields.ContainsKey("configuration"))
            Require(fields["configuration"]==null || fields["configuration"] is string,"configuration must be a string.");
        var r=Json.ConvertToType<Request>(fields);
        Validate(r);
        return r;
    }
    static void Validate(Request r) {
        Require(r != null && r.material != null, "Missing material.");
        Require(!string.IsNullOrWhiteSpace(r.model) && string.Equals(Path.GetExtension(r.model), ".sldprt", StringComparison.OrdinalIgnoreCase), "Expected a part file.");
        var m = r.material;
        Require(!string.IsNullOrWhiteSpace(m.name) && Finite(m.young_pa) && m.young_pa > 0 && m.poisson > -1 && m.poisson < 0.5 && Finite(m.density_kg_m3) && m.density_kg_m3 > 0, "Invalid isotropic material.");
        foreach (var rule in new[]{r.fixed_face,r.response_face}) {
            Require(rule != null, "Missing face selector.");
            if (rule.face_ids != null) {
                Require(!string.IsNullOrWhiteSpace(r.configuration) && SameDigest(r.model_sha256,r.model_sha256),
                    "CAD face IDs require a configuration and an approved model SHA-256.");
            } else {
                Require(rule.side == "min" || rule.side == "max", "Specify an axis and min/max side.");
                Axis(rule.axis);
            }
        }
        if (r.component == "projection")
            Require(r.direction != null && r.direction.Length == 3 && r.direction.All(Finite) &&
                    Math.Abs(Norm(r.direction)-1) < 1e-8, "A displacement projection requires a global unit direction.");
        else {
            Axis(r.component);
            Require(r.direction == null, "Specify direction only for projection.");
        }
        Require(r.extreme == "min" || r.extreme == "max", "Specify signed min/max.");
        Require(r.gravity_m_s2 != null && r.gravity_m_s2.Length == 3 && r.gravity_m_s2.All(Finite) && Norm(r.gravity_m_s2) > 0, "Invalid acceleration.");
        Require(r.mesh_mm != null && r.mesh_mm.Length >= 2 && r.mesh_mm.All(x => Finite(x) && x > 0), "At least two positive mesh sizes required.");
        for (int i=1;i<r.mesh_mm.Length;i++) Require(r.mesh_mm[i]<r.mesh_mm[i-1], "Mesh sizes must strictly decrease.");
        Require(Finite(r.mesh_rel_tol) && r.mesh_rel_tol>0 && Finite(r.balance_rel_tol) && r.balance_rel_tol>0, "Numerical tolerances required.");
    }

    static void RequireMeasurement(Measurement m, string source) {
        Require(m != null && m.node > 0 && m.face_nodes > 0 && Finite(m.value_mm) &&
            m.node_xyz_m != null && m.node_xyz_m.Length == 3 && m.node_xyz_m.All(Finite) &&
            m.reaction_N != null && m.reaction_N.Length == 3 && m.reaction_N.All(Finite),
            source + ": incomplete measurement.");
    }
    static void CheckReopened(Level row, string source) {
        RequireMeasurement(row.live,source + ".live");
        RequireMeasurement(row.reopened,source + ".reopened");
        var a=row.live; var b=row.reopened;
        Require(a.node==b.node,source+": reopened.node differs.");
        Require(a.face_nodes==b.face_nodes,source+": reopened.face_nodes differs.");
        Require(a.value_mm==b.value_mm,source+": reopened.value_mm differs.");
        Require(a.node_xyz_m.SequenceEqual(b.node_xyz_m),source+": reopened.node_xyz_m differs.");
        Require(a.reaction_N.SequenceEqual(b.reaction_N),source+": reopened.reaction_N differs.");
    }
    static string FreezeProvenance(string input,string directory,string requestHash,string modelPath,string modelHash) {
        string source=Path.Combine(Path.GetDirectoryName(input),"provenance.json");
        if (!Path.GetFileName(input).Equals("plan.json",StringComparison.OrdinalIgnoreCase) || !File.Exists(source)) return null;
        var provenance=ReadObject(source);
        if(!provenance.ContainsKey("kind") || !object.Equals(provenance["kind"],"static_plan")) return null;
        var frozen=Path.Combine(directory,"provenance.json");
        File.Copy(source,frozen);
        provenance=ReadObject(frozen);
        Require(object.Equals(Field(provenance,"kind"),"static_plan") && Number(Field(provenance,"schema_version"),"schema_version")==1 &&
            SameDigest(TextField(provenance,"request_sha256"),requestHash),"plan.json no longer matches its provenance.");
        var inputs=ObjectAt(Field(provenance,"inputs"),"inputs");
        var model=ObjectAt(Field(inputs,"model"),"model");
        Require(string.Equals(Path.GetFullPath(TextField(model,"path")),Path.GetFullPath(modelPath),StringComparison.OrdinalIgnoreCase) &&
            SameDigest(TextField(model,"sha256"),modelHash),"Model changed since planning.");
        foreach(var pair in inputs) {
            var doc=ObjectAt(pair.Value,pair.Key);
            Require(SameDigest(TextField(doc,"sha256"),Hash(TextField(doc,"path"))),pair.Key+": input changed since planning.");
        }
        return Hash(frozen);
    }
    static double[] BodyForce(Level row) {
        return row.gravity_m_s2.Select(g=>g*row.volume_m3*row.material_readback.density_kg_m3).ToArray();
    }
    static double ForceRatio(double[] reaction, double[] appliedForce) {
        double scale=Norm(appliedForce);
        Require(Finite(scale) && scale > 0, "Invalid applied force scale.");
        return Norm(reaction.Zip(appliedForce,(r,f)=>r+f).ToArray())/scale;
    }
    static double LevelBalance(Request r, Level row, string source) {
        CheckReopened(row,source);
        foreach (var pair in new[]{Tuple.Create(r.fixed_face.face_ids,row.fixed_face_ids),
                                    Tuple.Create(r.response_face.face_ids,row.response_face_ids)})
            Require(pair.Item1 == null || (pair.Item2 != null && pair.Item1.SequenceEqual(pair.Item2)),
                source + ": recorded CAD face IDs differ from the request.");
        Require(row.solver_code==0 && row.mesh_quality==1 && row.nodes>0 && row.elements>0 &&
            !row.large_displacement && !row.soft_spring && !row.inertial_relief, source + ": mesh or solver state.");
        var m=row.material_readback;
        Require(m!=null && Finite(row.volume_m3) && row.volume_m3>0 &&
            Math.Abs(m.young_pa/r.material.young_pa-1)<1e-7 && Math.Abs(m.poisson-r.material.poisson)<1e-8 &&
            Math.Abs(m.density_kg_m3/r.material.density_kg_m3-1)<1e-7, source + ": material or volume mismatch.");
        Require(row.gravity_m_s2!=null && row.gravity_m_s2.Length==3 &&
            row.gravity_m_s2.Zip(r.gravity_m_s2,(a,b)=>Math.Abs(a-b)<1e-8).All(x=>x),source + ": gravity mismatch.");
        var weight=BodyForce(row);
        Require(row.body_force_N!=null && row.body_force_N.Length==3 &&
            weight.Zip(row.body_force_N,Close).All(x=>x),source + ": body force mismatch.");
        var ratio=ForceRatio(row.live.reaction_N,weight);
        Require(Close(ratio,row.force_residual_ratio), source + ": recorded force residual differs.");
        return ratio;
    }
    static object EvidenceCheck(string id, string status, object observed, object expected, string threshold, params string[] paths) {
        return new { id=id, status=status, observed=observed, expected=expected, tolerance_source=threshold, evidence_refs=paths };
    }
    static GateResult Replay(Request r, IList<Level> levels) {
        Require(levels.Count>0 && levels.Count<=r.mesh_mm.Length,"Level count outside frozen mesh plan.");
        var result=new GateResult {stop_reason="need_adjacent_mesh"};
        double previousBalance=0;
        for (int i=0;i<levels.Count;i++) {
            var row=levels[i];
            var path="level-"+(i+1)+"/level.json";
            Require(!result.valid,path+": another level follows the first passing pair.");
            Require(Close(row.element_size_mm,r.mesh_mm[i]),path + ": size differs from frozen request.");
            double ratio=LevelBalance(r,row,path);
            result.checks.Add(EvidenceCheck("reopened","pass",row.reopened,row.live,"exact",path));
            bool balanced=ratio<=r.balance_rel_tol;
            result.checks.Add(EvidenceCheck("force_balance",balanced?"pass":"fail",ratio,r.balance_rel_tol,"request.json#balance_rel_tol",path));
            if(i>0) {
                var previous=levels[i-1];
                bool refined=row.element_size_mm<previous.element_size_mm && row.nodes>previous.nodes && row.elements>previous.elements;
                result.mesh_relative_change=refined && row.live.value_mm!=0
                    ? (double?)(Math.Abs(row.live.value_mm-previous.live.value_mm)/Math.Abs(row.live.value_mm)) : null;
                bool converged=result.mesh_relative_change.HasValue && result.mesh_relative_change.Value<=r.mesh_rel_tol;
                result.checks.Add(EvidenceCheck("adjacent_mesh",!result.mesh_relative_change.HasValue?"unknown":converged?"pass":"fail",
                    result.mesh_relative_change,r.mesh_rel_tol,"request.json#mesh_rel_tol","level-"+i+"/level.json",path));
                result.valid=converged && balanced && previousBalance<=r.balance_rel_tol;
                if (!refined) result.stop_reason="mesh_not_refined";
                else if (row.live.value_mm==0) result.stop_reason="zero_relative_denominator";
                else if (!converged) result.stop_reason="mesh_change_exceeds_limit";
                else result.stop_reason=result.valid?"first_passing_pair":"force_balance_exceeds_limit";
            }
            previousBalance=ratio;
        }
        return result;
    }
}
