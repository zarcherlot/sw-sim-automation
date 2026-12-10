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
            shells.Add(new {shell.Name,shell.State,shell.Formulation,shell.ShellThickness,shell.ShellUnit,
                shell.ShellOffsetOption,shell.ShellOffsetValue,faces,material=ModalMaterial(shell.GetShellMaterial())});
        }
        Require(solids.Count>0 && beams.Count+shells.Count>0,"Expected solids and at least one beam or shell in the saved study.");
        return new {solids,beams,shells};
    }

    static void ReadMixedAssemblyStatic(string requestPath,string directory) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        Keys(request,"model model_sha256 configuration study component_sha256 component_instances cwr cwr_sha256");
        string model=TextField(request,"model"), cwr=TextField(request,"cwr");
        string cwrDigest=TextField(request,"cwr_sha256");
        Require(Path.IsPathRooted(model) && AssemblyFileType(model,".sldasm") &&
            Path.IsPathRooted(cwr) && AssemblyFileType(cwr,".cwr"),"Expected absolute assembly and CWR paths.");
        var input=new AssemblyStaticInputs {model=Path.GetFullPath(model),model_hash=TextField(request,"model_sha256"),
            study=TextField(request,"study"),configuration=TextField(request,"configuration"),files=ModalComponentFiles(request),
            instances=ObjectAt(request["component_instances"],"component instances")};
        Require(input.files.Keys.Concat(new[]{input.ModelFile}).Select(Path.GetFileName)
            .Distinct(StringComparer.OrdinalIgnoreCase).Count()==input.files.Count+1,"Approved documents must have distinct file names.");
        CheckModalFiles(input.model,input.model_hash,input.files);
        var graph=AssemblyDependencyGraph(input);
        var references=CheckStoredAssemblyReferences(Path.GetDirectoryName(input.model),graph,true);
        Require(SameDigest(Hash(cwr),cwrDigest),"Approved mixed study CWR fingerprint differs.");
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            var instances=ModalAssemblyInstances(doc,input.files,input.instances);
            var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic,input.study,input.configuration,
                candidate=>candidate.MeshType==(int)swsMeshType_e.swsMeshTypeMixed);
            var options=study.StaticStudyOptions;
            string currentCwr=BoundStudyCwr(options.ResultFolder,input.model,input.study,cwr);
            VerifyStudyCwr(currentCwr,cwr,cwrDigest);
            Require(!options.LargeDisplacement2 && !options.UseSoftSpring2 && !options.UseInertialRelief2 &&
                options.ThermalResults==0 && !options.CheckFlowPressure2,
                "Expected small-displacement mixed mechanics with no artificial support or imported fields.");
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
            var boundaries=AssemblyStaticBoundaries(study).Select(item=>
                new {definition=AssemblyStaticBoundaryInventory(doc,item),parameters=item.State==0 ? SavedBoundaryParameters(doc,item) : null})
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
                boundaries,reactions=wrench,tables,open_warning=warning,native_solver_invoked=false});
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
        Require(SameDigest(Hash(cwr),cwrDigest),"Mixed CWR changed after close.");
    }
}
