using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static double[] CurvePointMm(ICurve curve, double u) {
        var point=Numbers(curve.Evaluate2(u,0)).Take(3).Select(x=>1000*x).ToArray();
        Require(point.Length==3 && point.All(Finite),"Invalid native curve point.");
        return point;
    }

    static void RefineEdgeBounds(ICurve curve, double u, double v, double[] p, double[] q,
                                 double length, double tolerance, double[] box) {
        double chord=Norm(p.Zip(q,(a,b)=>a-b).ToArray());
        Require(Finite(length) && length>=0 && length+1e-9+1e-12*chord>=chord,"Invalid trimmed arc length.");
        // The arc lies inside the ellipsoid with foci p and q and major axis length L.
        double excess=Math.Max(0,length-chord)*(length+chord);
        bool needsSplit=false;
        for(int i=0;i<3;i++) {
            double mid=(p[i]+q[i])/2;
            double radius=Math.Sqrt((p[i]-q[i])*(p[i]-q[i])+excess)/2;
            if(mid-radius<box[i]-tolerance || mid+radius>box[i+3]+tolerance) needsSplit=true;
        }
        if(!needsSplit) return;
        double split=(u+v)/2;
        Require(split>u && split<v,"Native curve precision is insufficient for the requested bounds.");
        var point=CurvePointMm(curve,split);
        for(int i=0;i<3;i++) {
            box[i]=Math.Min(box[i],point[i]);
            box[i+3]=Math.Max(box[i+3],point[i]);
        }
        RefineEdgeBounds(curve,u,split,p,point,1000*curve.GetLength3(u,split),tolerance,box);
        RefineEdgeBounds(curve,split,v,point,q,1000*curve.GetLength3(split,v),tolerance,box);
    }

    static object BoundaryInventory(IModelDoc2 doc, IBody2 body, int axis, double station, double band, double tolerance) {
        var output=new List<object>();
        var edges=EndEdges(body,axis,station,band);
        for(int i=0;i<edges.Length;i++) {
            var edge=edges[i]; var curve=edge.IGetCurve(); var trim=edge.GetCurveParams3();
            var vertices=new[]{edge.GetStartVertex() as IVertex,edge.GetEndVertex() as IVertex};
            Require((vertices[0]==null)==(vertices[1]==null),"Only one vertex of a free edge is available.");
            var ids=new string[2]; var points=new double[2][];
            for(int k=0;k<2;k++){
                var vertex=vertices[k];
                if(vertex==null) {
                    ids[k]="closed-"+i;
                    double u=k==0?trim.UMinValue:trim.UMaxValue;
                    points[k]=CurvePointMm(curve,u);
                } else {
                    var id=doc.Extension.GetPersistReference3(vertex) as byte[];
                    Require(id!=null && id.Length>0,"Cannot identify a native end vertex.");
                    ids[k]=Convert.ToBase64String(id);
                    points[k]=Numbers(vertex.GetPoint()).Select(x=>x*1000).ToArray();
                }
            }
            double length=1000*curve.GetLength3(trim.UMinValue,trim.UMaxValue);
            Require(Finite(length) && length>0,"Invalid native free-edge length.");
            var p=CurvePointMm(curve,trim.UMinValue);
            var q=CurvePointMm(curve,trim.UMaxValue);
            var box=p.Zip(q,Math.Min).Concat(p.Zip(q,Math.Max)).ToArray();
            double error=curve.IsLine()?0:tolerance;
            if(error>0) RefineEdgeBounds(curve,trim.UMinValue,trim.UMaxValue,p,q,length,error,box);
            output.Add(new{ids=ids,points_mm=points,length_mm=length,bounding_box_mm=box,bounds_error_mm=error});
        }
        return new{station_mm=station,edges=output};
    }

    static void ShellEnds(string file,string output) {
        string requestHash=Hash(file);
        var input=ReadObject(file);
        Keys(input,"model model_sha256 axis fixed_mm free_mm end_band_mm","bounds_tolerance_mm");
        string model=TextField(input,"model"), expected=TextField(input,"model_sha256");
        int axis=Axis(TextField(input,"axis"));
        double low=Number(input["fixed_mm"],"fixed_mm"),high=Number(input["free_mm"],"free_mm");
        double band=Number(input["end_band_mm"],"end_band_mm");
        double tolerance=input.ContainsKey("bounds_tolerance_mm")?Number(input["bounds_tolerance_mm"],"bounds_tolerance_mm"):0.001;
        Require(tolerance>0 && band>0 && Math.Abs(high-low)>2*band && Path.IsPathRooted(model)
                && SameDigest(Hash(model),expected),"Invalid end bands or native model fingerprint.");
        string copy=Path.Combine(output,"boundary_"+Guid.NewGuid().ToString("N").Substring(0,12)+".sldprt");
        File.Copy(model,copy);
        File.SetAttributes(copy,FileAttributes.Normal);
        Require(SameDigest(Hash(copy),expected),"Independent boundary work copy fingerprint differs.");
        string previous=sw.IActiveDoc2==null?null:sw.IActiveDoc2.GetTitle();
        bool owned=false;
        IModelDoc2 doc=null;
        try {
            doc=OpenCadPart(copy,true,out owned);
            Require(owned,"An independent read-only view of the part is required.");
            var body=OneSheet(doc);
            var ends=new[]{BoundaryInventory(doc,body,axis,low,band,tolerance),BoundaryInventory(doc,body,axis,high,band,tolerance)};
            Require(SameDigest(Hash(model),expected) && SameDigest(Hash(file),requestHash),"Native part or request changed.");
            Write(Path.Combine(output,"ends.json"),new{model_sha256=expected,request_sha256=requestHash,ends=ends});
            Console.WriteLine("Read both end-edge sets on the native sheet.");
        } finally {
            if(owned && doc!=null)sw.CloseDoc(doc.GetTitle());
            if(previous!=null){int e=0;sw.ActivateDoc3(previous,false,0,ref e);}
        }
    }
}
