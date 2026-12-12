using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static object[] BindNewEdgeWeld(IModelDoc2 doc,ICWStudy study,Dictionary<string,object> approved) {
        Require(AssemblyStaticBoundaries(study).All(item=>item.Type!=AssemblyEdgeWeldType),
            "The approved mixed study must be free of edge welds.");
        var groups=new[]{"face_1","face_2","edges"};
        var selections=groups.Select((group,index)=>{
            var values=ApprovedWeldArray(Field(approved,group),group);
            Require(values.Count==1,"This weld creation route requires one entity in "+group+".");
            return ResolveApprovedWeldEntity(doc,values[0],group,index==2 ? "edge_id" : "face_id");
        }).ToArray();
        var first=selections[0] as IFace2;
        var second=selections[1] as IFace2;
        var seam=selections[2] as IEdge;
        Require(first!=null && second!=null && seam!=null && AssemblyEntityInstance(first)!=AssemblyEntityInstance(second) &&
            AssemblyEntityInstance(first)==AssemblyEntityInstance(seam) && first.IGetSurface().IsPlane() &&
            second.IGetSurface().IsPlane() && seam.IGetCurve().IsLine() &&
            SavedWeldEntities(first.GetEdges()).Any(edge=>sw.IsSame(edge,seam)==1),
            "Expected two planar faces on distinct instances and their straight shell reference edge.");
        var manager=study.ShellManager;
        var shells=Enumerable.Range(0,manager.ShellCount).Select(i=>{
            int code;
            var shell=manager.GetShellAt(i,out code);
            Check(code,"Read saved shell "+i);
            return shell;
        }).SelectMany(shell=>Enumerable.Range(0,shell.EntityCount).Select(i=>shell.GetEntityAt(i))).ToArray();
        Require(shells.Any(face=>sw.IsSame(face,first)==1) && shells.All(face=>sw.IsSame(face,second)!=1),
            "Face group 1 must be in the native shell definition and face group 2 must be solid.");
        return selections;
    }

    static void CreateAssemblyEdgeWeld(string requestPath,string directory,ref string stage) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        const string identity="model model_sha256 configuration study component_sha256 component_instances";
        Keys(request,identity+" mesh_scale weld");
        double scale=Number(Field(request,"mesh_scale"),"mesh scale");
        Require(scale>0,"Expected a positive mesh scale for the created study handoff.");
        var weld=ObjectAt(Field(request,"weld"),"approved weld");
        Keys(weld,"weld_type face_1 face_2 edges");
        int weldType=0;
        Require(Number(Field(weld,"weld_type"),"weld type")==weldType,"This creation route supports double-sided fillet welds.");
        var input=MixedAssemblyInput(request);
        CheckModalFiles(input.model,input.model_hash,input.files);
        var graph=AssemblyDependencyGraph(input);
        CheckStoredAssemblyReferences(Path.GetDirectoryName(input.model),graph,true);
        stage="bind approved weld-free CAD and study";
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            ModalAssemblyInstances(doc,input.files,input.instances);
            RequireWeldBodies(doc,true);
            var study=SelectMixedAssemblyStudy(doc,input);
            BindNewEdgeWeld(doc,study,weld);
            Write(Path.Combine(directory,"weld-source.json"),new {study.Name,study.ConfigurationName,
                existing_welds=0,approved_model_sha256=input.model_hash,approved_request_sha256=Hash(frozen),warning});
        });
        stage="create the native weld on the private assembly copy";
        string work=Path.Combine(directory,"work"), model=Path.Combine(work,input.ModelFile);
        var components=CopyAssemblyPackage(input,work,graph,directory);
        var expected=new Dictionary<string,object>(weld);
        WithAssemblyPackage(model,input,false,(doc,warning)=>{
            ModalAssemblyInstances(doc,components,input.instances);
            RequireWeldBodies(doc,true);
            var study=SelectMixedAssemblyStudy(doc,input);
            var selections=BindNewEdgeWeld(doc,study,weld);
            study.StaticStudyOptions.ResultFolder=directory;
            doc.ClearSelection2(true);
            int code;
            var connector=study.LoadsAndRestraintsManager.AddEdgeWeldConnector((IFace2)selections[0],
                (IFace2)selections[1],new[]{selections[2]},weldType,out code);
            Write(Path.Combine(directory,"weld-api.json"),new {code,label=((swsEdgeWeldCreationErrorCode_e)code).ToString(),
                returned=connector!=null,sw_version=sw.RevisionNumber(),simulation_version=sim.VersionNumber});
            string method="native_api";
            object controls=null;
            if (code==(int)swsEdgeWeldCreationErrorCode_e.swsEdgeWeldCreationError_WrongEdgeSelection && connector==null) {
                Require(AssemblyStaticBoundaries(study).All(item=>item.Type!=AssemblyEdgeWeldType),
                    "A failed native API call left a weld in the private study.");
                doc.ClearSelection2(true);
                controls=WeldPropertyManager.Create(doc,selections);
                method="native_property_manager";
            } else {
                Check(code,"Create native edge weld");
                Require(connector!=null,"The native edge weld is unavailable.");
            }
            var saved=AssemblyStaticBoundaries(study).Where(item=>item.Type==AssemblyEdgeWeldType && item.State==0).Single();
            expected.Add("name",saved.Name);
            var readback=ReadSavedEdgeWeld(doc,study,saved,false,expected);
            int errors=0,warnings=0;
            doc.SetSaveFlag();
            bool written=doc.Save3(1,ref errors,ref warnings);
            Write(Path.Combine(directory,"weld-creation.json"),new {method,controls,api_code=code,weld=readback,saved=written,
                errors,warnings,solver_invoked=false,adapter_process_id=Process.GetCurrentProcess().Id});
            Require(written && errors==0,"Save the newly created native edge weld.");
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
        var handoff=identity.Split(' ').ToDictionary(key=>key,key=>request[key]);
        handoff["model"]=model;
        handoff["model_sha256"]=Hash(model);
        handoff["component_sha256"]=components;
        handoff.Add("expected_welds",new[]{expected});
        string reopen=Path.Combine(directory,"reopen-request.json"), solve=Path.Combine(directory,"approved-solve.json");
        Write(reopen,handoff);
        handoff.Add("mesh_scale",scale);
        Write(solve,handoff);
        Console.WriteLine(Json.Serialize(new {reopen_request=reopen,reopen_request_sha256=Hash(reopen),
            approved_solve=solve,approved_solve_sha256=Hash(solve),native_adapter_process_id=Process.GetCurrentProcess().Id}));
    }
}
