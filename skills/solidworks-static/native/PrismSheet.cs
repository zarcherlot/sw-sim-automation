using System;
using System.IO;
using System.Linq;
using SolidWorks.Interop.sldworks;
public partial class StaticRunner {
    public sealed class PrismSegment { public string kind; public double[] a,b,middle; }
    public sealed class PrismFrame { public double[] origin_mm,section_x,extrusion_axis; }
    public sealed class PrismSpecification {
        public string source,source_sha256;
        public double span_mm;
        public PrismSegment[] segments;
        public PrismFrame frame;
    }
    static double SketchMetres(double mm) {return Math.Round(mm,9)*0.001;}
    static void SavePrismFile(IModelDoc2 doc,string path) {
        int e=0,w=0;
        Require(doc.Extension.SaveAs3(path,0,3,null,null,ref e,ref w) && e==0 && File.Exists(path),"Cannot save prismatic work copy: "+e);
    }
    static double[] PrismTransform(PrismFrame frame) {
        var x=frame.section_x;
        var z=frame.extrusion_axis;
        Require(new[]{x,z,frame.origin_mm}.All(v=>v!=null && v.Length==3 && v.All(Finite)) &&
                Math.Abs(Norm(x)-1)<1e-8 && Math.Abs(Norm(z)-1)<1e-8 &&
                Math.Abs(x.Zip(z,(a,b)=>a*b).Sum())<1e-8,"The extrusion frame must have perpendicular unit axes.");
        var y=new[]{z[1]*x[2]-z[2]*x[1],z[2]*x[0]-z[0]*x[2],z[0]*x[1]-z[1]*x[0]};
        return x.Concat(y).Concat(z).Concat(frame.origin_mm.Select(mm=>mm*0.001)).Concat(new[]{1.0,0,0,0}).ToArray();
    }
    static void RebuildPrism(string request,string output) {
        var spec=Json.Deserialize<PrismSpecification>(File.ReadAllText(request));
        Require(spec!=null && spec.span_mm>0 && Finite(spec.span_mm) && spec.segments!=null && spec.segments.Length>0
                && SameDigest(Hash(spec.source),spec.source_sha256),"Invalid prismatic section or source fingerprint.");
        var placement=spec.frame==null?null:PrismTransform(spec.frame);
        var previous=sw.IActiveDoc2==null?null:sw.IActiveDoc2.GetTitle();
        var doc=sw.NewDocument(sw.GetDocumentTemplate(1,"",0,0,0),0,0,0) as IModelDoc2;
        Require(doc!=null,"Cannot open the default native part template.");
        IModelDoc2 placed=null;
        try {
            doc.ClearSelection2(true);
            Require(GlobalXY(doc).Select2(false,0),"Cannot select the global XY plane.");
            var manager=doc.SketchManager;
            manager.InsertSketch(true);
            var sketch=manager.ActiveSketch;
            Require(sketch!=null,"Cannot start the profile sketch.");
            manager.AddToDB=true;
            try {
                foreach(var seg in spec.segments) {
                    Require(new[]{seg.a,seg.b,seg.middle}.All(p=>p!=null && p.Length==2 && p.All(Finite)),"Invalid section point.");
                    var a=seg.a.Select(SketchMetres).ToArray(); var b=seg.b.Select(SketchMetres).ToArray();
                    var m=seg.middle.Select(SketchMetres).ToArray();
                    ISketchSegment written=null;
                    if(seg.kind=="line") written=manager.CreateLine(a[0],a[1],0,b[0],b[1],0);
                    if(seg.kind=="arc") written=manager.Create3PointArc(a[0],a[1],0,b[0],b[1],0,m[0],m[1],0);
                    Require(written!=null,"Cannot create an analytic section segment.");
                }
            } finally {manager.AddToDB=false;}
            Require(((Array)sketch.GetSketchSegments()).Length==spec.segments.Length,"Incomplete profile sketch.");
            manager.InsertSketch(true);
            var feature=doc.IFeatureByPositionReverse(0);
            doc.ClearSelection2(true);
            Require(feature!=null && feature.GetTypeName2()=="ProfileFeature" && feature.Select2(false,0),"Cannot select the open sketch.");
            doc.FeatureManager.FeatureExtruRefSurface3(true,false,0,0,6,0,SketchMetres(spec.span_mm),0,false,false,false,false,0,0,false,false,false,false,false,false,false,true);
            var body=OneSheet(doc);
            double area=Faces(body).Sum(f=>f.GetArea());
            var result=doc;
            if(placement!=null) {
                var math=(IMathUtility)sw.GetMathUtility();
                var transform=(MathTransform)math.CreateTransform(placement);
                var temporary=body.Copy2(false) as IBody2;
                Require(transform!=null && temporary!=null && temporary.ApplyTransform(transform),"Cannot place the temporary surface in the approved frame.");
                placed=sw.NewDocument(sw.GetDocumentTemplate(1,"",0,0,0),0,0,0) as IModelDoc2;
                Require(placed!=null && ((IPartDoc)placed).CreateFeatureFromBody3(temporary,false,0)!=null,
                        "Cannot save the placed surface as a new feature.");
                Require(Close(Faces(OneSheet(placed)).Sum(f=>f.GetArea()),area),"Rigid placement changed the surface area.");
                result=placed;
            }
            result.ClearSelection2(true);
            string name="prism_"+Guid.NewGuid().ToString("N").Substring(0,12);
            string model=Path.Combine(output,name+".sldprt"), step=Path.Combine(output,name+".step");
            SavePrismFile(result,model); SavePrismFile(result,step);
            Require(SameDigest(Hash(spec.source),spec.source_sha256),"Source CAD changed.");
            Write(Path.Combine(output,"import.json"),new{source=spec.source,source_sha256=spec.source_sha256,model=model,
                model_sha256=Hash(model),exported_step=step,exported_step_sha256=Hash(step),surface_area_m2=area,
                sheet_bodies=1,solid_bodies=0,frame=spec.frame});
        } finally {
            if(placed!=null) sw.CloseDoc(placed.GetTitle());
            sw.CloseDoc(doc.GetTitle());
            if(previous!=null){int e=0;sw.ActivateDoc3(previous,false,0,ref e);}
        }
    }
}
