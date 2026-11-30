using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static object BoundaryInventory(IModelDoc2 doc, IBody2 body, int axis, double station, double band) {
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
                    points[k]=Numbers(curve.Evaluate2(u,0)).Take(3).Select(x=>x*1000).ToArray();
                } else {
                    var id=doc.Extension.GetPersistReference3(vertex) as byte[];
                    Require(id!=null && id.Length>0,"Cannot identify a native end vertex.");
                    ids[k]=Convert.ToBase64String(id);
                    points[k]=Numbers(vertex.GetPoint()).Select(x=>x*1000).ToArray();
                }
            }
            double length=1000*curve.GetLength3(trim.UMinValue,trim.UMaxValue);
            Require(Finite(length) && length>0,"Invalid native free-edge length.");
            output.Add(new{ids=ids,points_mm=points,length_mm=length});
        }
        return new{station_mm=station,edges=output};
    }

    static void ShellEnds(string file,string output) {
        string requestHash=Hash(file);
        var input=ReadObject(file);
        Keys(input,"model model_sha256 axis fixed_mm free_mm end_band_mm");
        string model=TextField(input,"model"), expected=TextField(input,"model_sha256");
        int axis=Axis(TextField(input,"axis"));
        double low=Number(input["fixed_mm"],"fixed_mm"),high=Number(input["free_mm"],"free_mm");
        double band=Number(input["end_band_mm"],"end_band_mm");
        Require(band>0 && Math.Abs(high-low)>2*band && Path.IsPathRooted(model)
                && SameDigest(Hash(model),expected),"Invalid end bands or native model fingerprint.");
        string copy=Path.Combine(output,"boundary_"+Guid.NewGuid().ToString("N").Substring(0,12)+".sldprt");
        File.Copy(model,copy);
        File.SetAttributes(copy,FileAttributes.Normal);
        Require(SameDigest(Hash(copy),expected),"Independent boundary work copy fingerprint differs.");
        string previous=sw.IActiveDoc2==null?null:sw.IActiveDoc2.GetTitle();
        int errors=0,warnings=0;
        var doc=sw.OpenDoc6(copy,1,3,"",ref errors,ref warnings);
        bool owned=doc!=null && string.Equals(Path.GetFullPath(doc.GetPathName()),Path.GetFullPath(copy),StringComparison.OrdinalIgnoreCase);
        try {
            Require(owned,"An independent read-only view of the part is required.");
            var body=OneSheet(doc);
            var ends=new[]{BoundaryInventory(doc,body,axis,low,band),BoundaryInventory(doc,body,axis,high,band)};
            Require(SameDigest(Hash(model),expected) && SameDigest(Hash(file),requestHash),"Native part or request changed.");
            Write(Path.Combine(output,"ends.json"),new{model_sha256=expected,request_sha256=requestHash,ends=ends});
            Console.WriteLine("Read both end-edge sets on the native sheet.");
        } finally {
            if(owned)sw.CloseDoc(doc.GetTitle());
            if(previous!=null){int e=0;sw.ActivateDoc3(previous,false,0,ref e);}
        }
    }
}
