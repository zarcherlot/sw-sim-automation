using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    static object MixedAssemblyMaterials(IModelDoc2 doc, ICWStudy study) {
        var solids=new List<object>();
        for (int i=0;i<study.SolidManager.ComponentCount;i++) {
            int code;
            var component=study.SolidManager.GetComponentAt(i,out code);
            Check(code,"Read mixed study component");
            for (int j=0;j<component.SolidBodyCount;j++) {
                var body=component.GetSolidBodyAt(j,out code);
                Check(code,"Read mixed study solid");
                solids.Add(new {instance=component.ComponentName,body.SolidBodyName,material=ModalMaterial(body.GetSolidBodyMaterial())});
            }
        }
        var beams=new List<object>();
        for (int i=0;i<study.BeamManager.BeamCount;i++) {
            int code;
            var beam=study.BeamManager.GetBeamBodyAt(i,out code);
            Check(code,"Read mixed study beam");
            beams.Add(new {beam.BeamBodyName,beam.BeamType,beam.BeamEnd1ConnectionType,beam.BeamEnd2ConnectionType,
                beam.BeamTorsionalConstant,beam.BeamTorsionalConstantUnit,beam.BeamShearY,beam.BeamShearZ,
                material=ModalMaterial(beam.GetBeamBodyMaterial())});
        }
        var shells=new List<object>();
        for (int i=0;i<study.ShellManager.ShellCount;i++) {
            int code;
            var shell=study.ShellManager.GetShellAt(i,out code);
            Check(code,"Read mixed study shell");
            var faces=Enumerable.Range(0,shell.EntityCount)
                .Select(j=>ModalAssemblySelection(doc,shell.GetEntityAt(j),0)).ToArray();
            Require(shell.State!=0 || (Finite(shell.ShellThickness) && shell.ShellThickness>0),
                "Active shell has no positive approved thickness: "+shell.Name);
            shells.Add(new {shell.Name,shell.State,shell.Formulation,shell.ShellThickness,shell.ShellUnit,
                shell.ShellOffsetOption,shell.ShellOffsetValue,faces,material=ModalMaterial(shell.GetShellMaterial())});
        }
        Require(solids.Count>0 && beams.Count+shells.Count>0,"Expected solids and at least one beam or shell in the saved study.");
        return new {solids,beams,shells};
    }

    static AssemblyStaticInputs MixedAssemblyInput(Dictionary<string,object> request) {
        string model=TextField(request,"model");
        Require(Path.IsPathRooted(model) && AssemblyFileType(model,".sldasm"),"Expected an absolute mixed assembly path.");
        var input=new AssemblyStaticInputs {model=Path.GetFullPath(model),model_hash=TextField(request,"model_sha256"),
            study=TextField(request,"study"),configuration=TextField(request,"configuration"),files=ModalComponentFiles(request),
            instances=ObjectAt(request["component_instances"],"component instances")};
        if (request.ContainsKey("weld") || request.ContainsKey("expected_welds")) {
            input.weldParts=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
            IEnumerable<Dictionary<string,object>> welds=request.ContainsKey("weld") ?
                new[]{ObjectAt(request["weld"],"weld")} : ApprovedWelds(request).Values.ToArray();
            foreach (var weld in welds) foreach (var item in ApprovedWeldArray(Field(weld,"face_1"),"face_1")) {
                var instance=TextField(ObjectAt(item,"shell face"),"instance");
                Require(input.instances.ContainsKey(instance),"Unknown shell instance: "+instance);
                var entry=ObjectAt(input.instances[instance],"shell instance");
                var file=AssemblyRelativeFile(TextField(entry,"file"));
                Require(input.files.ContainsKey(file) && AssemblyFileType(file,".sldprt"),"Unapproved shell part.");
                input.weldParts[file]=TextField(entry,"configuration");
            }
        }
        Require(input.CwrFile.IndexOfAny(Path.GetInvalidFileNameChars())<0,"The mixed study must form a valid CWR name.");
        Require(input.files.Keys.Concat(new[]{input.ModelFile}).Select(Path.GetFileName)
            .Distinct(StringComparer.OrdinalIgnoreCase).Count()==input.files.Count+1,"Approved documents must have distinct file names.");
        return input;
    }

    static ICWStudy SelectMixedAssemblyStudy(IModelDoc2 doc, AssemblyStaticInputs input) {
        var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic,input.study,input.configuration,
            candidate=>candidate.MeshType==(int)swsMeshType_e.swsMeshTypeMixed);
        var options=study.StaticStudyOptions;
        Require(!options.LargeDisplacement2 && !options.UseSoftSpring2 && !options.UseInertialRelief2 &&
            options.ThermalResults==0 && !options.CheckFlowPressure2,
            "Expected small-displacement mixed mechanics with no artificial support or imported fields.");
        return study;
    }

    static void SetMixedAssemblyGravity(IModelDoc2 doc, ICWStudy study, double[] requested, string directory) {
        var matches=AssemblyStaticBoundaries(study).Where(boundary=>boundary.State==0 && boundary.Type==AssemblyGravityType).ToArray();
        Require(matches.Length==1,"A mixed gravity change requires one active saved gravity load.");
        var item=matches[0];
        var gravity=(ICWGravity)item;
        int selection;
        var reference=item.GetReferenceGeometry(out selection);
        Require(reference!=null && sw.IsSame(reference,GlobalXY(doc))==1 && gravity.Unit==(int)swsUnit_e.swsUnitSI,
            "Mixed gravity must use SI and the saved global XY basis.");
        var original=SavedGravityAcceleration(gravity);
        gravity.GravityBeginEdit();
        gravity.SetGravitationalAcclerationValues(requested[0],requested[1],requested[2]);
        int code=gravity.GravityEndEdit();
        var applied=code==0 ? SavedGravityAcceleration(gravity) : null;
        Write(Path.Combine(directory,"gravity-change.json"),new {code,original_m_s2=original,requested_m_s2=requested,applied_m_s2=applied});
        Check(code,"Edit saved mixed gravity");
        Require(applied.Zip(requested,Close).All(equal=>equal),"The native mixed gravity change differs from approval.");
        SaveAssemblyStaticCopy(doc,Path.Combine(directory,"save-gravity.json"));
    }

    static void ReadMixedAssemblyStatic(string requestPath,string directory) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        Keys(request,"model model_sha256 configuration study component_sha256 component_instances cwr cwr_sha256","expected_welds");
        var input=MixedAssemblyInput(request);
        var expectedWelds=ApprovedWelds(request);
        string cwr=TextField(request,"cwr"),cwrDigest=TextField(request,"cwr_sha256");
        Require(Path.IsPathRooted(cwr) && AssemblyFileType(cwr,".cwr"),"Expected an absolute mixed CWR path.");
        CheckModalFiles(input.model,input.model_hash,input.files);
        var graph=AssemblyDependencyGraph(input);
        var references=CheckStoredAssemblyReferences(Path.GetDirectoryName(input.model),graph,true);
        Require(SameDigest(Hash(cwr),cwrDigest),"Approved mixed study CWR fingerprint differs.");
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            if (expectedWelds!=null) RequireWeldBodies(doc,true);
            var instances=ModalAssemblyInstances(doc,input.files,input.instances);
            var study=SelectMixedAssemblyStudy(doc,input);
            string currentCwr=BoundStudyCwr(study.StaticStudyOptions.ResultFolder,input.model,input.study,cwr);
            VerifyStudyCwr(currentCwr,cwr,cwrDigest);
            var mesh=study.Mesh;
            Require(study.Results!=null && mesh.MeshState==(int)swsMeshState_e.swsMeshStateExistsAndCurrent &&
                mesh.Quality==(int)swsMeshQuality_e.swsMeshQualityHigh,"Expected current high-quality mixed results.");
            var coordinates=ArchiveShellRows(mesh.GetNodes(),4);
            var positions=coordinates.ToDictionary(row=>PositiveMeshIndex(row[0]),row=>row.Skip(1).ToArray());
            var raw=Numbers(mesh.GetElements());
            Require(positions.Count==mesh.NodeCount && mesh.ElementCount>0 && raw.Length%mesh.ElementCount==0,
                "Mixed native mesh counts differ from the exported tables.");
            int width=raw.Length/mesh.ElementCount;
            Require(width>=11,"Unsupported native mixed element row width.");
            var elements=ArchiveShellRows(raw,width);
            var inventory=elements.GroupBy(row=>row.Skip(1).Take(10).Count(id=>id>0))
                .ToDictionary(group=>group.Key,group=>group.Count());
            Require(inventory.ContainsKey(10) && (inventory.ContainsKey(3) || inventory.ContainsKey(6)) &&
                inventory.Keys.All(count=>count==3 || count==6 || count==10),"Unexpected Beam3, Tri6 or Tet10 inventory.");
            var nodal=ReadSolidNodalDisplacementData(study);
            var reactions=ReadSolidNodalReactionData(study);
            int code;
            var stress=Numbers(study.Results.GetStress(0,1,null,(int)swsStrengthUnit_e.swsStrengthUnitNewtonPerSquareMillimeter,out code));
            Check(code,"Read native mixed nodal stress output");
            ArchiveShellCsv(directory,"nodes.csv","id,x_m,y_m,z_m",coordinates);
            ArchiveShellCsv(directory,"elements-native.csv","id,"+
                string.Join(",",Enumerable.Range(1,width-1).Select(index=>"c"+index)),elements);
            ExportTet10NodalField(Path.Combine(directory,"displacements.csv"),"id,ux_mm,uy_mm,uz_mm",positions,nodal,5,1,2,3);
            ExportTet10NodalField(Path.Combine(directory,"reactions.csv"),"id,fx_N,fy_N,fz_N,mx_N_m,my_N_m,mz_N_m",
                positions,reactions,9,1,2,3,5,6,7);
            ExportTet10NodalField(Path.Combine(directory,"stress-native.csv"),"id,sx_MPa,sy_MPa,sz_MPa,txy_MPa,tyz_MPa,txz_MPa,von_MPa",
                positions,stress,12,1,2,3,4,5,6,10);
            var wrench=SumSolidNodalWrench(reactions,positions,positions.Keys,false);
            var materials=MixedAssemblyMaterials(doc,study);
            var contactRecord=new AssemblyDefinitionReadback();
            var contacts=AssemblyContactDefinition(doc,study,contactRecord,null,false);
            var nativeBoundaries=AssemblyStaticBoundaries(study);
            CheckApprovedWeldNames(nativeBoundaries,expectedWelds);
            var boundaries=nativeBoundaries.Select(item=>
                new {definition=AssemblyStaticBoundaryInventory(doc,item),parameters=item.State!=0 ? null :
                    item.Type==AssemblyEdgeWeldType ? ReadSavedEdgeWeld(doc,study,item,true,
                        expectedWelds==null ? null : expectedWelds[item.Name]) : SavedBoundaryParameters(doc,item)})
                .ToArray();
            VerifyStudyCwr(currentCwr,cwr,cwrDigest);
            var tables=new[]{"nodes.csv","elements-native.csv","displacements.csv","reactions.csv","stress-native.csv"}
                .ToDictionary(name=>name,name=>Hash(Path.Combine(directory,name)));
            Write(Path.Combine(directory,"mixed-static.json"),new {schema_version=1,model=input.model,model_sha256=input.model_hash,
                cwr=Path.GetFullPath(cwr),cwr_sha256=cwrDigest,study=study.Name,configuration=study.ConfigurationName,
                component_instances=instances,component_sha256=input.files,stored_references=references,
                result_step=1,frame="assembly_global",mesh.NodeCount,mesh.ElementCount,
                element_inventory=inventory.OrderBy(row=>row.Key).Select(row=>new {populated_slots=row.Key,count=row.Value}).ToArray(),
                native_element_row_width=width,materials,contacts,contact_selection_ids=contactRecord.selection_ids,
                boundaries,reactions=wrench,tables,open_warning=warning,native_solver_invoked=false,
                native_adapter_process_id=System.Diagnostics.Process.GetCurrentProcess().Id});
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
        Require(SameDigest(Hash(cwr),cwrDigest),"Mixed CWR changed after close.");
    }

    static void RerunMixedAssemblyStatic(string requestPath, string directory, ref string stage) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        Keys(request,"model model_sha256 configuration study component_sha256 component_instances mesh_scale",
            "cwr cwr_sha256 gravity_m_s2 expected_welds");
        var input=MixedAssemblyInput(request);
        var expectedWelds=ApprovedWelds(request);
        input.scale=Number(request["mesh_scale"],"mesh scale");
        Require(input.scale>0,"Expected a positive mixed mesh scale.");
        var acceleration=request.ContainsKey("gravity_m_s2") ? AssemblyVector(request["gravity_m_s2"],"gravity_m_s2") : null;
        Require(acceleration==null || (acceleration.All(Finite) && Finite(Norm(acceleration)) && Norm(acceleration)>0),
            "Expected a finite, nonzero mixed gravity acceleration.");
        Require(request.ContainsKey("cwr")==request.ContainsKey("cwr_sha256"),"Provide both source CWR path and SHA-256.");
        CheckModalFiles(input.model,input.model_hash,input.files);
        string sourceFolder=Path.GetDirectoryName(input.model);
        var graph=AssemblyDependencyGraph(input);
        CheckStoredAssemblyReferences(sourceFolder,graph,true);

        stage="read the approved mixed study and component instances";
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            if (expectedWelds!=null) RequireWeldBodies(doc,!request.ContainsKey("cwr"));
            var study=SelectMixedAssemblyStudy(doc,input);
            ModalAssemblyInstances(doc,input.files,input.instances);
            if (request.ContainsKey("cwr")) {
                string sourceCwr=TextField(request,"cwr");
                Require(Path.IsPathRooted(sourceCwr) && AssemblyFileType(sourceCwr,".cwr"),"Expected absolute source CWR path.");
                string active=BoundStudyCwr(study.StaticStudyOptions.ResultFolder,input.model,study.Name,sourceCwr);
                VerifyStudyCwr(active,sourceCwr,TextField(request,"cwr_sha256"));
            }
            var definition=new Dictionary<string,object> {
                {"Name",study.Name},{"ConfigurationName",study.ConfigurationName},{"MeshType",study.MeshType},
                {"warning",warning},{"materials",MixedAssemblyMaterials(doc,study)}};
            if (expectedWelds!=null) definition.Add("welds",ReadActiveEdgeWelds(doc,study,false,expectedWelds));
            Write(Path.Combine(directory,"definition-source.json"),definition);
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
        stage="persist mixed work copy references";
        string work=Path.Combine(directory,"work"), model=Path.Combine(work,input.ModelFile), cwr=Path.Combine(directory,input.CwrFile);
        var components=CopyAssemblyPackage(input,work,graph,directory);
        var references=CheckStoredAssemblyReferences(work,graph,true);
        if (acceleration!=null) {
            stage="persist the approved gravity change";
            WithAssemblyPackage(model,input,false,(doc,warning)=>{
                ModalAssemblyInstances(doc,components,input.instances);
                SetMixedAssemblyGravity(doc,SelectMixedAssemblyStudy(doc,input),acceleration,directory);
            });
        }
        if (expectedWelds!=null) {
            stage="reopen the mixed work copy and bind approved weld selections";
            WithAssemblyPackage(model,input,true,(doc,warning)=>{
                ModalAssemblyInstances(doc,components,input.instances);
                RequireWeldBodies(doc,true);
                var study=SelectMixedAssemblyStudy(doc,input);
                var welds=ReadActiveEdgeWelds(doc,study,false,expectedWelds);
                Write(Path.Combine(directory,"welds-work.json"),new {warning,welds});
            });
        }
        SolveAssemblyPackage(input,model,cwr,directory,components,doc=>{
            if (expectedWelds!=null) RequireWeldBodies(doc,true);
            return SelectMixedAssemblyStudy(doc,input);
        },digest=>{
            string modelHash=Hash(model);
            CheckModalFiles(model,modelHash,components);
            CheckModalFiles(input.model,input.model_hash,input.files);
            Require(SameDigest(AssemblyCwrDigest(directory,cwr,true),digest),"Mixed CWR changed during native save.");
            string reopenRequest=Path.Combine(directory,"reopen-request.json");
            var handoff=new Dictionary<string,object> {
                {"model",model},{"model_sha256",modelHash},{"cwr",cwr},{"cwr_sha256",digest},
                {"study",input.study},{"configuration",input.configuration},
                {"component_sha256",components},{"component_instances",input.instances}};
            if (expectedWelds!=null) handoff.Add("expected_welds",request["expected_welds"]);
            Write(reopenRequest,handoff);
            var files=new[]{"request.json","definition-source.json","reopen-request.json","mesh.json","mesh-basis.json",
                            "save-mesh.json","solver-start.json","solver.json","save.json",input.CwrFile,"work/"+input.ModelFile}
                .Concat(components.Keys.Select(file=>"work/"+file));
            if (acceleration!=null) files=files.Concat(new[]{"gravity-change.json","save-gravity.json"});
            if (expectedWelds!=null) files=files.Concat(new[]{"welds-work.json"});
            string receipt=Path.Combine(directory,"mixed-static-solve.json");
            Write(receipt,new {schema="mixed-assembly-static-solve/1",native_solver_invoked=true,
                native_adapter_process_id=System.Diagnostics.Process.GetCurrentProcess().Id,saved_references=references,
                files=AssemblyInventory(new Bundle(directory),files)});
            Console.WriteLine(Json.Serialize(new {receipt,sha256=Hash(receipt),cwr,cwr_sha256=digest,
                native_adapter_process_id=System.Diagnostics.Process.GetCurrentProcess().Id,
                reopen_request=reopenRequest,reopen_request_sha256=Hash(reopenRequest),native_solver_invoked=true,
                native_reopen_succeeded=false}));
        },ref stage);
    }
}
