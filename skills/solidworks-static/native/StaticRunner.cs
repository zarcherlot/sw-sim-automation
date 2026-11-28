using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.cosworks;

public class FaceRule { public string axis, side; }
public class MaterialInput { public string name; public double young_pa, poisson, density_kg_m3; }
public class Request {
    public string model, configuration, component, extreme;
    public FaceRule fixed_face, response_face;
    public MaterialInput material;
    public double[] gravity_m_s2, mesh_mm;
    public double mesh_rel_tol, balance_rel_tol;
}
public class Measurement {
    public int node, face_nodes;
    public double value_mm;
    public double[] node_xyz_m, reaction_N;
}
public class Level {
    public string study, model, cwr, cwr_sha256;
    public double element_size_mm, volume_m3, force_residual_ratio;
    public int nodes, elements, solver_code, mesh_quality;
    public bool large_displacement, soft_spring, inertial_relief;
    public double[] fixed_box_m, response_box_m, body_force_N, gravity_m_s2;
    public double fixed_area_m2, response_area_m2;
    public MaterialInput material_readback;
    public Measurement live, reopened;
}
public class StaticRunner {
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
    static ISldWorks sw;
    static ICosmosWorks sim;
    static void Require(bool ok, string msg) { if (!ok) throw new InvalidOperationException(msg); }
    static void Check(int error, string stage) { Require(error == 0, stage + " returned " + error); }
    static bool Finite(double x) { return !double.IsNaN(x) && !double.IsInfinity(x); }
    static double Norm(double[] v) { return Math.Sqrt(v.Sum(x => x*x)); }
    static double[] Numbers(object a) {
        Require(a is Array, "Simulation returned no numerical array.");
        return ((Array)a).Cast<object>().Select(Convert.ToDouble).ToArray();
    }
    static string Hash(string path) {
        using (var h = SHA256.Create())
        using (var f = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
            return BitConverter.ToString(h.ComputeHash(f)).Replace("-", "").ToLowerInvariant();
    }
    static void Write(string path, object data) {
        string stage = path + ".tmp";
        File.WriteAllText(stage, Json.Serialize(data), new UTF8Encoding(false));
        File.Move(stage, path);
    }
    static int Axis(string name) {
        int i = Array.IndexOf(new[]{"X","Y","Z"}, name);
        Require(i >= 0, "Axis must be X, Y or Z."); return i;
    }
    static void Validate(Request r) {
        Require(r != null && r.material != null, "Missing material.");
        Require(File.Exists(r.model) && string.Equals(Path.GetExtension(r.model), ".sldprt", StringComparison.OrdinalIgnoreCase), "Expected a part file.");
        var m = r.material;
        Require(!string.IsNullOrWhiteSpace(m.name) && Finite(m.young_pa) && m.young_pa > 0 && m.poisson > -1 && m.poisson < 0.5 && Finite(m.density_kg_m3) && m.density_kg_m3 > 0, "Invalid isotropic material.");
        foreach (var rule in new[]{r.fixed_face,r.response_face}) {
            Require(rule != null && (rule.side == "min" || rule.side == "max"), "Each face requires an axis and min/max side."); Axis(rule.axis);
        }
        Axis(r.component);
        Require(r.extreme == "min" || r.extreme == "max", "Specify signed min/max.");
        Require(r.gravity_m_s2 != null && r.gravity_m_s2.Length == 3 && r.gravity_m_s2.All(Finite) && Norm(r.gravity_m_s2) > 0, "Invalid acceleration.");
        Require(r.mesh_mm != null && r.mesh_mm.Length >= 2 && r.mesh_mm.All(x => Finite(x) && x > 0), "At least two positive mesh sizes required.");
        for (int i=1;i<r.mesh_mm.Length;i++) Require(r.mesh_mm[i]<r.mesh_mm[i-1], "Mesh sizes must strictly decrease.");
        Require(Finite(r.mesh_rel_tol) && r.mesh_rel_tol>0 && Finite(r.balance_rel_tol) && r.balance_rel_tol>0, "Numerical tolerances required.");
    }
    static void Keys(object value,string allowed) {
        var fields=value as Dictionary<string,object>;
        Require(fields!=null,"Expected a JSON object.");
        var names=allowed.Split(' ');
        var unknown=fields.Keys.Except(names).ToArray();
        Require(unknown.Length==0,"Unsupported field(s): "+string.Join(",",unknown));
        var missing=names.Except(new[]{"configuration"}).Except(fields.Keys).ToArray();
        Require(missing.Length==0,"Missing field(s): "+string.Join(",",missing));
    }
    static IModelDoc2 OpenPart(string path, bool readOnly, out bool owned) {
        path = Path.GetFullPath(path);
        int e=0,w=0;
        var doc=(IModelDoc2)sw.GetOpenDocumentByName(path);
        owned = doc == null;
        if (owned) doc=sw.OpenDoc6(path,1,readOnly ? 3 : 1,"",ref e,ref w);
        Require(doc!=null, "Open part failed " + e);
        doc=(IModelDoc2)sw.ActivateDoc3(doc.GetTitle(),false,0,ref e);
        Require(doc!=null && string.Equals(Path.GetFullPath(doc.GetPathName()),path,StringComparison.OrdinalIgnoreCase),"Active part path mismatch.");
        Require(sim.ActiveDoc!=null, "Simulation document unavailable.");
        return doc;
    }
    static IBody2[] Bodies(IModelDoc2 model) {
        var bodies=((IPartDoc)model).GetBodies2(0,false) as Array;
        return bodies==null ? new IBody2[0] : bodies.Cast<IBody2>().ToArray();
    }
    static IFace2[] Faces(IBody2 b) { return ((Array)b.GetFaces()).Cast<IFace2>().ToArray(); }
    static IFace2 Resolve(IBody2 body, FaceRule rule) {
        int a=Axis(rule.axis);
        double sign=rule.side=="max" ? 1 : -1;
        var dir=new double[3]; dir[a]=sign;
        double x,y,z;
        Require(body.GetExtremePoint(dir[0],dir[1],dir[2],out x,out y,out z), "Body extent unavailable.");
        double coordinate=new[]{x,y,z}[a];
        var matches=Faces(body).Where(f=>{
            if (!f.IGetSurface().IsPlane()) return false;
            double[] n=Numbers(f.Normal), p=Numbers(f.IGetSurface().PlaneParams);
            return n.Length==3 && sign*n[a]>1-1e-8 && Math.Abs(p[3+a]-coordinate)<1e-8;
        }).ToArray();
        Require(matches.Length==1, "Face selection "+rule.axis+"/"+rule.side+" matched "+matches.Length+" faces.");
        return matches[0];
    }
    static IFeature GlobalXY(IModelDoc2 doc) {
        for(var f=doc.IFirstFeature(); f!=null; f=f.IGetNextFeature()) {
            if(f.GetTypeName2()!="RefPlane") continue;
            var plane=(IRefPlane)f.GetSpecificFeature2();
            var t=Numbers(plane.Transform.ArrayData);
            if(t.Length>=13 && Enumerable.Range(0,9).All(i=>Math.Abs(t[i]-(i%4==0?1:0))<1e-9)
               && Enumerable.Range(9,3).All(i=>Math.Abs(t[i])<1e-9)) return f;
        }
        throw new InvalidOperationException("Global XY reference plane unavailable.");
    }
    static MaterialInput Material(ICWStudy study, MaterialInput requested) {
        int e;
        var c=study.SolidManager.GetComponentAt(0,out e); Check(e,"Get component");
        var b=c.GetSolidBodyAt(0,out e); Check(e,"Get simulation body");
        var m=b.GetDefaultMaterial();
        m.MaterialUnits=0; m.ModelType=0; m.MaterialName=requested.name;
        m.SetPropertyByName2("EX",requested.young_pa,false);
        m.SetPropertyByName2("NUXY",requested.poisson,false);
        m.SetPropertyByName2("DENS",requested.density_kg_m3,false);
        Check(b.SetSolidBodyMaterial(m),"Set material");
        m=b.GetSolidBodyMaterial(); bool curve;
        var saved=new MaterialInput {name=m.MaterialName,young_pa=m.GetPropertyByName2(0,"EX",out curve),poisson=m.GetPropertyByName2(0,"NUXY",out curve),density_kg_m3=m.GetPropertyByName2(0,"DENS",out curve)};
        Require(m.ModelType==0 && Math.Abs(saved.young_pa/requested.young_pa-1)<1e-7 && Math.Abs(saved.poisson-requested.poisson)<1e-8 && Math.Abs(saved.density_kg_m3/requested.density_kg_m3-1)<1e-7, "Material readback differs.");
        return saved;
    }
    static double[] Bind(ICWStudy study, IModelDoc2 doc, IFace2 face, double[] acc) {
        int e,selection;
        var lm=study.LoadsAndRestraintsManager;
        var fixture=lm.AddRestraint(0,new object[]{face},null,out e);
        Check(e,"Fix face");
        var item=(ICWLoadsAndRestraints)fixture;
        var bound=(IFace2)item.GetEntityAt(0,out selection);
        Require(fixture.RestraintType==0 && item.EntityCount==1 && sw.IsSame(face,bound)==1, "Fixture readback differs.");
        var basis=GlobalXY(doc);
        var gravity=lm.AddGravity(basis,out e); Check(e,"Add gravity");
        gravity.GravityBeginEdit(); gravity.Unit=0;
        gravity.SetGravitationalAcclerationValues(acc[0],acc[1],acc[2]);
        Check(gravity.GravityEndEdit(),"Set gravity");
        var gItem=(ICWLoadsAndRestraints)gravity;
        var refPlane=gItem.GetReferenceGeometry(out selection);
        Require(refPlane!=null && sw.IsSame(basis,refPlane)==1, "Gravity basis mismatch.");
        double gx,gy,gz; gravity.GetGravitationalAcclerationValues(out gx,out gy,out gz);
        var g=new[]{gx,gy,gz};
        Require(lm.Count==2 && gravity.Unit==0 && g.Zip(acc,(v,w)=>Math.Abs(v-w)).All(d=>d<1e-8), "Gravity readback differs: "+string.Join(",",g));
        return g;
    }
    static Dictionary<int,double[]> Nodes(ICWMesh mesh, IFace2 face) {
        int count;
        var values=Numbers(mesh.GetNodeDataFromEntity(face,out count));
        Require(count>0 && values.Length==count*4, "Unexpected face node layout: "+count+"/"+values.Length);
        var nodes=new Dictionary<int,double[]>();
        for(int i=0;i<values.Length;i+=4) nodes.Add((int)values[i],new[]{values[i+1],values[i+2],values[i+3]});
        return nodes;
    }
    static Measurement Read(ICWStudy study, IFace2 clamp, IFace2 probe, Request r) {
        var end=Nodes(study.Mesh,probe);
        var fixedIds=Nodes(study.Mesh,clamp);
        int e, a=Axis(r.component);
        var res=study.Results; Require(res!=null, "Missing native results.");
        var u=Numbers(res.GetTranslationalDisplacement(1,null,0,out e)); Check(e,"Read displacements");
        Require(u.Length%5==0, "Unexpected displacement layout.");
        var value=new Measurement {face_nodes=end.Count,reaction_N=new double[3]};
        double best=r.extreme=="min"?double.PositiveInfinity:double.NegativeInfinity;
        var seen=new HashSet<int>();
        for(int i=0;i<u.Length;i+=5) {
            int n=(int)u[i]; if(!end.ContainsKey(n)) continue;
            double v=u[i+1+a]; Require(Finite(v) && seen.Add(n),"Invalid or duplicate displacement.");
            if(r.extreme=="min" ? v<best : v>best) {best=v;value.node=n;value.node_xyz_m=end[n];}
        }
        Require(seen.Count==end.Count && Finite(best),"Incomplete probe field."); value.value_mm=best;
        var forces=Numbers(res.GetReactionForcesAndMoments(1,null,0,out e)); Check(e,"Read reactions");
        Require(forces.Length%9==0,"Unexpected nodal reaction layout: "+forces.Length);
        var supports=new HashSet<int>();
        for(int i=0;i<forces.Length;i+=9) {
            int n=(int)forces[i]; if(!fixedIds.ContainsKey(n)) continue;
            Require(supports.Add(n),"Duplicate reaction node.");
            for(int j=0;j<3;j++) value.reaction_N[j]+=forces[i+1+j];
        }
        Require(supports.Count==fixedIds.Count && value.reaction_N.All(Finite), "Incomplete reaction field.");
        return value;
    }
    static Level SolveLevel(Request r,string directory,double size) {
        Directory.CreateDirectory(directory);
        var row=new Level {element_size_mm=size,study="Static",model=Path.Combine(directory,"work_"+Guid.NewGuid().ToString("N").Substring(0,12)+".sldprt")};
        File.Copy(r.model,row.model);
        File.SetAttributes(row.model,FileAttributes.Normal);
        bool owned;
        var doc=OpenPart(row.model,false,out owned);
        try {
            var configs=((Array)doc.GetConfigurationNames()).Cast<string>().ToArray();
            Require(configs.Length==1 || !string.IsNullOrWhiteSpace(r.configuration),"Specify the target configuration for a multi-configuration part.");
            if(!string.IsNullOrWhiteSpace(r.configuration)) {
                Require(configs.Contains(r.configuration) && (doc.ConfigurationManager.ActiveConfiguration.Name==r.configuration || doc.ShowConfiguration2(r.configuration)),"Requested configuration is unavailable.");
            }
            var sm=sim.ActiveDoc.StudyManager;
            Require(sm.StudyCount==0,"New-study mode expects a part with zero studies.");
            var bodies=Bodies(doc); Require(bodies.Length==1,"Exactly one solid body required.");
            var b=bodies[0]; var fixedFace=Resolve(b,r.fixed_face); var probe=Resolve(b,r.response_face);
            Require(sw.IsSame(fixedFace,probe)!=1,"Fixed and measurement faces coincide.");
            row.volume_m3=Numbers(b.GetMassProperties(1))[3]; Require(row.volume_m3>0,"Invalid volume.");
            row.fixed_area_m2=fixedFace.GetArea(); row.response_area_m2=probe.GetArea();
            row.fixed_box_m=Numbers(fixedFace.GetBox()); row.response_box_m=Numbers(probe.GetBox());
            int e,w=0;
            var study=sm.CreateNewStudy3(row.study,0,0,out e); Check(e,"Create static study");
            var options=study.StaticStudyOptions;
            options.LargeDisplacement2=false; options.UseInertialRelief2=false; options.UseSoftSpring2=false;
            row.large_displacement=options.LargeDisplacement2; row.inertial_relief=options.UseInertialRelief2; row.soft_spring=options.UseSoftSpring2;
            Require(!row.large_displacement && !row.inertial_relief && !row.soft_spring,"Static study options mismatch.");
            options.ResultFolder=directory;
            row.material_readback=Material(study,r.material);
            row.gravity_m_s2=Bind(study,doc,fixedFace,r.gravity_m_s2);
            row.body_force_N=row.gravity_m_s2.Select(v=>v*row.volume_m3*row.material_readback.density_kg_m3).ToArray();
            var mesh=study.Mesh; mesh.MesherType=0; mesh.Quality=1;
            Check(study.CreateMesh(0,size,size*0.05),"Mesh");
            row.mesh_quality=mesh.Quality; row.nodes=mesh.NodeCount; row.elements=mesh.ElementCount;
            Require(row.nodes>0 && row.elements>0 && row.mesh_quality==1 && !mesh.IsMeshFailed2,"Mesh invalid.");
            Console.Error.WriteLine("Solving "+size+" mm, "+row.elements+" elements");
            row.solver_code=study.RunAnalysis(); Check(row.solver_code,"Native solver");
            row.live=Read(study,fixedFace,probe,r);
            row.force_residual_ratio=Norm(row.live.reaction_N.Zip(row.body_force_N,(a,f)=>a+f).ToArray())/Norm(row.body_force_N);
            e=0; Require(doc.Save3(1,ref e,ref w) && e==0,"Saving study failed "+e);
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        var files=Directory.GetFiles(directory,"*.cwr",SearchOption.AllDirectories);
        Require(files.Length==1 && new FileInfo(files[0]).Length>0,"Expected one new CWR in the run directory.");
        row.cwr=files[0]; row.cwr_sha256=Hash(row.cwr);
        doc=OpenPart(row.model,true,out owned);
        try {
            var sm=sim.ActiveDoc.StudyManager; Require(sm.StudyCount==1,"Saved study count mismatch."); sm.ActiveStudy=0;
            var st=sm.GetStudy(0); Require(st.Name==row.study,"Saved study name mismatch.");
            var b=Bodies(doc).Single();
            row.reopened=Read(st,Resolve(b,r.fixed_face),Resolve(b,r.response_face),r);
            Require(row.live.value_mm==row.reopened.value_mm && row.live.node==row.reopened.node && row.live.reaction_N.SequenceEqual(row.reopened.reaction_N),"Reopened result differs.");
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        Write(Path.Combine(directory,"level.json"),row); return row;
    }
    static void Inspect(string file,string directory) {
        bool owned; var doc=OpenPart(file,true,out owned);
        try {
            var bodies=Bodies(doc); var sm=sim.ActiveDoc.StudyManager;
            var result=new {model=Path.GetFullPath(file),sha256=Hash(file),configuration=doc.ConfigurationManager.ActiveConfiguration.Name,
                configurations=((Array)doc.GetConfigurationNames()).Cast<string>().ToArray(),
                studies=Enumerable.Range(0,sm.StudyCount).Select(i=>sm.GetStudy(i).Name).ToArray(),
                bodies=bodies.Select(b=>new{volume_m3=Numbers(b.GetMassProperties(1))[3],box_m=Numbers(b.GetBodyBox()),
                    faces=Faces(b).Select(f=>new{area_m2=f.GetArea(),box_m=Numbers(f.GetBox()),planar=f.IGetSurface().IsPlane(),normal=f.IGetSurface().IsPlane()?Numbers(f.Normal):null}).ToArray()}).ToArray()};
            Write(Path.Combine(directory,"inspection.json"),result); Console.WriteLine(Json.Serialize(result));
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
    }
    [STAThread] public static int Main(string[] args) {
        Mutex mutex=null; bool locked=false;
        try {
            mutex=new Mutex(false,@"Local\SwStaticNativeAdapter");
            try { locked=mutex.WaitOne(0); } catch(AbandonedMutexException) { locked=true; }
            Require(locked,"Another native adapter is using this SOLIDWORKS session. Retry once it finishes.");
            CultureInfo.CurrentCulture=CultureInfo.InvariantCulture;
            Require(args.Length==3,"Expected inspect|solve, input file, fresh output directory.");
            var path=Path.GetFullPath(args[1]); var dir=Path.GetFullPath(args[2]);
            Require(!Directory.Exists(dir) && !File.Exists(dir),"Output directory must be new.");
            Directory.CreateDirectory(dir);
            sw=(ISldWorks)Marshal.GetActiveObject("SldWorks.Application");
            var cb=(ICwAddincallback)sw.GetAddInObject("CosmosWorks.CosmosWorks");
            Require(cb!=null,"SOLIDWORKS Simulation add-in unavailable."); sim=cb.CosmosWorks;
            if(args[0]=="inspect") {Inspect(path,dir);return 0;}
            Require(args[0]=="solve","Unknown operation.");
            string frozen=Path.Combine(dir,"request.json"); File.Copy(path,frozen);
            string raw=File.ReadAllText(frozen); var fields=(Dictionary<string,object>)Json.DeserializeObject(raw);
            Keys(fields,"model configuration material fixed_face response_face gravity_m_s2 component extreme mesh_mm mesh_rel_tol balance_rel_tol");
            foreach(var key in new[]{"fixed_face","response_face"}) Keys(fields[key],"axis side");
            Keys(fields["material"],"name young_pa poisson density_kg_m3");
            var r=Json.Deserialize<Request>(raw); Validate(r); string modelHash=Hash(r.model);
            var levels=new List<Level>(); double? change=null; bool ok=false;
            foreach(var size in r.mesh_mm) {
                var row=SolveLevel(r,Path.Combine(dir,"level-"+(levels.Count+1)),size);
                if(levels.Count>0) {
                    var previous=levels.Last();
                    if(row.nodes>previous.nodes && row.elements>previous.elements && row.live.value_mm!=0)
                        change=Math.Abs(row.live.value_mm-previous.live.value_mm)/Math.Abs(row.live.value_mm);
                    else change=null;
                    ok=change.HasValue && change<=r.mesh_rel_tol && row.force_residual_ratio<=r.balance_rel_tol && previous.force_residual_ratio<=r.balance_rel_tol;
                }
                levels.Add(row); if(ok) break;
            }
            Require(Hash(r.model)==modelHash,"Source model changed during run.");
            var summary=new{input_sha256=modelHash,request_sha256=Hash(frozen),configuration=r.configuration ?? "sole configuration",component=r.component,extreme=r.extreme,unit="mm",
                mesh_relative_change=change,mesh_relative_tolerance=r.mesh_rel_tol,balance_relative_tolerance=r.balance_rel_tol,valid=ok,
                engineering_requirement="not_specified",levels=levels.ToArray()};
            Write(Path.Combine(dir,"summary.json"),summary); Console.WriteLine(Json.Serialize(summary)); return ok?0:3;
        } catch(Exception e) {Console.Error.WriteLine(e.ToString());return 2;}
        finally { if(locked) mutex.ReleaseMutex(); if(mutex!=null) mutex.Dispose(); }
    }
}
