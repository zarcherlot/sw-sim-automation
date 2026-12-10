using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    const int AssemblyEdgeWeldType=41;

    static object[] SavedWeldEntities(object raw) {
        var list=raw as Array;
        return list==null ? (raw==null ? new object[0] : new[]{raw}) : list.Cast<object>().ToArray();
    }

    static object SavedWeldEdge(IModelDoc2 doc, IEdge edge) {
        var id=doc.Extension.GetPersistReference3(edge) as byte[];
        Require(id!=null && id.Length>0,"The weld edge has no persistent geometry reference.");
        var owner=AssemblyEntityOwner(edge);
        var start=edge.GetStartVertex() as IVertex;
        var end=edge.GetEndVertex() as IVertex;
        return new {edge_id=Convert.ToBase64String(id),instance=AssemblyEntityInstance(edge),
            start_global_m=start==null ? null : AssemblyGlobalVector(Numbers(start.GetPoint()),owner,true),
            end_global_m=end==null ? null : AssemblyGlobalVector(Numbers(end.GetPoint()),owner,true)};
    }

    static object SavedWeldFace(IModelDoc2 doc, object face) {
        var id=doc.Extension.GetPersistReference3(face) as byte[];
        Require(id!=null && id.Length>0,"The weld face has no persistent geometry reference.");
        return new {face_id=Convert.ToBase64String(id),geometry=ModalAssemblySelection(doc,face,0)};
    }

    static object ReadSavedEdgeWeld(IModelDoc2 doc, ICWStudy study, ICWLoadsAndRestraints item, bool fields) {
        var weld=(ICWEdgeWeldConnector)item;
        int code;
        int weldType=weld.GetEdgeWeldType(out code);
        Check(code,"Read saved weld type");
        var first=SavedWeldEntities(weld.GetFirstFace(out code));
        Check(code,"Read saved weld first face set");
        var second=SavedWeldEntities(weld.GetSecondFace(out code));
        Check(code,"Read saved weld second face set");
        var edges=SavedWeldEntities(weld.GetEdgeList(out code));
        Check(code,"Read saved weld intersecting edges");
        Require(first.Length>0 && first.All(face=>face is IFace2) && second.Length>0 && second.All(face=>face is IFace2) &&
            edges.Length>0 && edges.All(edge=>edge is IEdge),"The saved edge weld has incomplete face or edge selections.");
        var face1=first.Select(face=>SavedWeldFace(doc,face)).ToArray();
        var face2=second.Select(face=>SavedWeldFace(doc,face)).ToArray();
        var seam=edges.Cast<IEdge>().Select(edge=>SavedWeldEdge(doc,edge)).ToArray();
        object loads=null;
        if (fields) {
            bool strengthCheck;
            Require(study.Results!=null,"No results for the saved edge weld.");
            var raw=study.Results.GetEdgeWeldResults(item.Name,(int)swsUnit_e.swsUnitSI,out strengthCheck,out code);
            Check(code,"Read saved edge weld forces");
            var data=Numbers(raw);
            Require(data.Length==18 && data.All(Finite),"Unexpected native edge weld result layout.");
            string[] labels={"weld_size","throat_size","joint_normal_force_per_length","weld_axis_shear_per_length",
                "surface_normal_shear_per_length","bending_moment_per_length"};
            var statistics=labels.Select((label,index)=>{
                double min=data[3*index],max=data[3*index+1],mean=data[3*index+2];
                Require((min<=mean || Close(min,mean)) && (mean<=max || Close(mean,max)),"Inconsistent edge weld extrema: "+label);
                return new {quantity=label,minimum=min,maximum=max,mean};
            }).ToArray();
            loads=new {code,unit_system="swsUnitSI",native_sizing_check_passed=strengthCheck,statistics,data_raw=data};
        }
        return new {kind="edge_weld",name=item.Name,state=item.State,weld_type=weldType,
            face_1=face1,face_2=face2,edges=seam,loads};
    }

    static void ReadPartEdgeWeldStatic(string requestPath, string directory) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        Keys(request,"model model_sha256 configuration study","cwr cwr_sha256");
        string model=TextField(request,"model"),modelHash=TextField(request,"model_sha256");
        string name=TextField(request,"study"),configuration=TextField(request,"configuration");
        Require(Path.IsPathRooted(model) && AssemblyFileType(model,".sldprt") &&
            SameDigest(Hash(model),modelHash),"Expected the approved saved weld part and its SHA-256.");
        bool fields=request.ContainsKey("cwr");
        Require(fields==request.ContainsKey("cwr_sha256"),"Provide both the weld CWR and its SHA-256.");
        string cwr=fields ? TextField(request,"cwr") : null,cwrHash=fields ? TextField(request,"cwr_sha256") : null;
        Require(!fields || (Path.IsPathRooted(cwr) && AssemblyFileType(cwr,".cwr") && SameDigest(Hash(cwr),cwrHash)),
            "Expected the approved weld CWR and its SHA-256.");
        var previous=sw.IActiveDoc2;
        bool owned;
        var doc=OpenPart(model,true,out owned);
        object report;
        try {
            var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic,name,configuration,
                candidate=>IsShellArchiveStudy(candidate) || candidate.MeshType==(int)swsMeshType_e.swsMeshTypeMixed);
            string active=fields ? BoundStudyCwr(study.StaticStudyOptions.ResultFolder,model,name,cwr) : null;
            if (fields) VerifyStudyCwr(active,cwr,cwrHash);
            var welds=AssemblyStaticBoundaries(study).Where(item=>item.Type==AssemblyEdgeWeldType && item.State==0)
                .Select(item=>ReadSavedEdgeWeld(doc,study,item,fields)).ToArray();
            Require(welds.Length>0,"No active saved edge welds in the approved study.");
            if (fields) VerifyStudyCwr(active,cwr,cwrHash);
            report=new {schema_version=1,model=Path.GetFullPath(model),model_sha256=modelHash,study=name,configuration,
                cwr,cwr_sha256=cwrHash,welds,native_solver_invoked=false,
                native_adapter_process_id=System.Diagnostics.Process.GetCurrentProcess().Id};
        } finally {
            if (owned) sw.CloseDoc(doc.GetTitle());
            if (previous!=null) { int code=0; sw.ActivateDoc3(previous.GetTitle(),false,0,ref code); }
        }
        Require(SameDigest(Hash(model),modelHash) && (!fields || SameDigest(Hash(cwr),cwrHash)),
            "The native weld part or CWR changed during readback.");
        Write(Path.Combine(directory,"edge-weld-static.json"),report);
    }
}
