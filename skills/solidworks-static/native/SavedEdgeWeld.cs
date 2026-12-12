using System;
using System.Collections;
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
        var cadFace=(IFace2)face;
        var normal=cadFace.IGetSurface().IsPlane() ?
            AssemblyGlobalVector(Numbers(cadFace.Normal),AssemblyEntityOwner(face),false) : null;
        return new {face_id=Convert.ToBase64String(id),instance=AssemblyEntityInstance(face),normal_global=normal,
            geometry=ModalAssemblySelection(doc,face,0)};
    }

    static IList ApprovedWeldArray(object value, string field) {
        var list=value as IList;
        Require(list!=null && list.Count>0,"Expected a nonempty array for "+field+".");
        return list;
    }

    static Dictionary<string,Dictionary<string,object>> ApprovedWelds(Dictionary<string,object> request) {
        if (!request.ContainsKey("expected_welds")) return null;
        var definitions=new Dictionary<string,Dictionary<string,object>>(StringComparer.Ordinal);
        foreach (var value in ApprovedWeldArray(Field(request,"expected_welds"),"expected_welds")) {
            var weld=ObjectAt(value,"expected weld");
            Keys(weld,"name weld_type face_1 face_2 edges");
            string name=TextField(weld,"name");
            Require(!definitions.ContainsKey(name),"Duplicate approved weld name: "+name);
            definitions.Add(name,weld);
        }
        return definitions;
    }

    static void CheckApprovedWeldSelection(IModelDoc2 doc, Dictionary<string,object> approval, string group,
                                           string idField, object[] actual) {
        var expected=ApprovedWeldArray(Field(approval,group),group);
        Require(expected.Count==actual.Length,"The saved weld selection count differs for "+group+".");
        var unmatched=new List<object>(actual);
        foreach (var value in expected) {
            var entity=ResolveApprovedWeldEntity(doc,value,group,idField);
            string instance=AssemblyEntityInstance(entity);
            int index=unmatched.FindIndex(candidate=>AssemblyEntityInstance(candidate)==instance && sw.IsSame(entity,candidate)==1);
            Require(index>=0,"The saved weld selection differs on "+instance+" in "+group+".");
            unmatched.RemoveAt(index);
        }
    }

    static object ResolveApprovedWeldEntity(IModelDoc2 doc,object value,string group,string idField) {
        var selection=ObjectAt(value,group);
        Keys(selection,"instance "+idField);
        string instance=TextField(selection,"instance");
        int status;
        var entity=doc.Extension.GetObjectByPersistReference3(DecodeCadId(TextField(selection,idField)),out status);
        Require(status==0 && entity!=null && AssemblyEntityInstance(entity)==instance,
            "The approved weld selection did not resolve to "+instance+" in "+group+" (status "+status+").");
        return entity;
    }

    static void CheckApprovedWeldNames(IEnumerable<ICWLoadsAndRestraints> boundaries,
                                       Dictionary<string,Dictionary<string,object>> expected) {
        if (expected==null) return;
        var active=boundaries.Where(item=>item.Type==AssemblyEdgeWeldType && item.State==0).Select(item=>item.Name).ToArray();
        Require(active.Length==expected.Count && expected.Keys.All(active.Contains),
            "The active native weld names differ from the approved selection inventory.");
    }

    static object[] ReadActiveEdgeWelds(IModelDoc2 doc, ICWStudy study, bool fields,
                                        Dictionary<string,Dictionary<string,object>> expected) {
        var boundaries=AssemblyStaticBoundaries(study);
        CheckApprovedWeldNames(boundaries,expected);
        var welds=boundaries.Where(item=>item.Type==AssemblyEdgeWeldType && item.State==0)
            .Select(item=>ReadSavedEdgeWeld(doc,study,item,fields,expected==null ? null : expected[item.Name])).ToArray();
        Require(welds.Length>0,"No active saved edge welds in the approved study.");
        return welds;
    }

    static object ReadSavedEdgeWeld(IModelDoc2 doc, ICWStudy study, ICWLoadsAndRestraints item, bool fields,
                                    Dictionary<string,object> approved=null) {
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
        if (approved!=null) {
            Require(Number(Field(approved,"weld_type"),"weld_type")==weldType,"The saved weld type differs from approval.");
            CheckApprovedWeldSelection(doc,approved,"face_1","face_id",first);
            CheckApprovedWeldSelection(doc,approved,"face_2","face_id",second);
            CheckApprovedWeldSelection(doc,approved,"edges","edge_id",edges);
        }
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

    static void ReadEdgeWeldStatic(string requestPath, string directory) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        string model=TextField(request,"model"),modelHash=TextField(request,"model_sha256");
        string name=TextField(request,"study"),configuration=TextField(request,"configuration");
        bool assembly=AssemblyFileType(model,".sldasm");
        const string required="model model_sha256 configuration study";
        const string results="cwr cwr_sha256";
        if (assembly) Keys(request,required+" component_sha256 component_instances",results+" expected_welds");
        else Keys(request,required,results);
        Require(Path.IsPathRooted(model) && (assembly || AssemblyFileType(model,".sldprt")) &&
            SameDigest(Hash(model),modelHash),"Expected the approved saved weld model and its SHA-256.");
        bool fields=request.ContainsKey("cwr");
        Require(fields==request.ContainsKey("cwr_sha256"),"Provide both the weld CWR and its SHA-256.");
        string cwr=fields ? TextField(request,"cwr") : null,cwrHash=fields ? TextField(request,"cwr_sha256") : null;
        Require(!fields || (Path.IsPathRooted(cwr) && AssemblyFileType(cwr,".cwr") && SameDigest(Hash(cwr),cwrHash)),
            "Expected the approved weld CWR and its SHA-256.");
        if (assembly) {
            ReadAssemblyEdgeWeldStatic(request,directory,cwr,cwrHash);
            return;
        }
        var previous=sw.IActiveDoc2;
        bool owned;
        var doc=OpenPart(model,true,out owned);
        object report;
        try {
            var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic,name,configuration,
                candidate=>IsShellArchiveStudy(candidate) || candidate.MeshType==(int)swsMeshType_e.swsMeshTypeMixed);
            string active=fields ? BoundStudyCwr(study.StaticStudyOptions.ResultFolder,model,name,cwr) : null;
            if (fields) VerifyStudyCwr(active,cwr,cwrHash);
            var welds=ReadActiveEdgeWelds(doc,study,fields,null);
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

    static void ReadAssemblyEdgeWeldStatic(Dictionary<string,object> request, string directory, string cwr, string cwrHash) {
        var input=MixedAssemblyInput(request);
        var expected=ApprovedWelds(request);
        CheckModalFiles(input.model,input.model_hash,input.files);
        var references=CheckStoredAssemblyReferences(Path.GetDirectoryName(input.model),AssemblyDependencyGraph(input),true);
        bool fields=cwr!=null;
        object report=null;
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            var instances=ModalAssemblyInstances(doc,input.files,input.instances);
            RequireWeldBodies(doc,true);
            var study=SelectMixedAssemblyStudy(doc,input);
            if (fields) Require(study.Results!=null && study.Mesh.MeshState==(int)swsMeshState_e.swsMeshStateExistsAndCurrent,
                "The saved weld results do not belong to a current mesh.");
            string active=fields ? BoundStudyCwr(study.StaticStudyOptions.ResultFolder,input.model,input.study,cwr) : null;
            if (fields) VerifyStudyCwr(active,cwr,cwrHash);
            var welds=ReadActiveEdgeWelds(doc,study,fields,expected);
            if (fields) VerifyStudyCwr(active,cwr,cwrHash);
            report=new {schema_version=1,input.model,model_sha256=input.model_hash,input.study,input.configuration,
                cwr,cwr_sha256=cwrHash,welds,component_instances=instances,component_sha256=input.files,stored_references=references,
                open_warning=warning,native_solver_invoked=false,native_adapter_process_id=System.Diagnostics.Process.GetCurrentProcess().Id};
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
        Require(!fields || SameDigest(Hash(cwr),cwrHash),"The approved weld CWR changed during readback.");
        Write(Path.Combine(directory,"edge-weld-static.json"),report);
    }
}
