using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    sealed class ApprovedThermalInterface {
        public string name;
        public AssemblyCreationFace source, target;
        public double resistance;
    }

    static ApprovedThermalInterface[] ApprovedThermalInterfaces(Dictionary<string,object> request, AssemblyStaticInputs input) {
        if (!request.ContainsKey("interfaces")) return null;
        var pairs=AssemblyEvidenceRows(Field(request,"interfaces"),"approved thermal interfaces").Select(row=>{
            Keys(row,"name source target resistance_m2_K_W");
            Func<object,AssemblyCreationFace> face=raw=>{
                var value=ObjectAt(raw,"approved thermal interface face");
                Keys(value,"component face_id");
                string component=TextField(value,"component"), id=TextField(value,"face_id");
                DecodeCadId(id);
                Require(input.instances.ContainsKey(component),"Unapproved thermal interface instance: "+component);
                return new AssemblyCreationFace {instance=component,id=id};
            };
            var source=face(row["source"]);
            var target=face(row["target"]);
            double resistance=Number(row["resistance_m2_K_W"],"approved distributed resistance");
            Require(source.instance!=target.instance && resistance>0,
                "A thermal interface requires distinct instances and a positive distributed resistance.");
            return new ApprovedThermalInterface {name=TextField(row,"name"),source=source,target=target,resistance=resistance};
        }).ToArray();
        Require(pairs.Length>0 && pairs.Select(pair=>pair.name).Distinct(StringComparer.Ordinal).Count()==pairs.Length,
            "Provide one or more uniquely named thermal interfaces.");
        return pairs;
    }

    static Dictionary<string,object>[] ReadThermalResistancePairs(IModelDoc2 doc, ICWMesh mesh, ICWContactManager manager,
            Dictionary<string,ModalInstance> instances, ApprovedThermalInterface[] approved) {
        Require(manager.ContactSetCount==(approved==null ? 1 : approved.Length),
            "Saved thermal interface count differs from approval.");
        var remaining=approved==null ? null : approved.Select(pair=>new {
            pair,source=ResolveNewAssemblyFace(doc,pair.source),target=ResolveNewAssemblyFace(doc,pair.target)}).ToList();
        var assigned=new List<IFace2>();
        return Enumerable.Range(0,manager.ContactSetCount).Select(index=>{
            var contact=manager.GetContactSetAt(index);
            double resistance=contact.ResistanceValue;
            Require(contact.State==0 && contact.ContactSetType==(int)swsContactSetTypeThermal_e.swsContactSetTypeThermalResistance &&
                contact.SourceEntityCount==1 && contact.TargetEntityCount==1 &&
                contact.Options==(int)swsNoPenetrationOption_e.swsNoPenetrationOptionSurfaceToSurface &&
                contact.ResistanceType==(int)swsResistanceType_e.swsResistanceTypeDistributed &&
                contact.ResistanceUnit==(int)swsUnitSystem_e.swsUnitSystemSI && Finite(resistance) && resistance>0,
                "Expected an active surface-to-surface distributed thermal resistance (SI).");
            int sourceCode,targetCode;
            var source=contact.GetSourceEntityAt(0,out sourceCode) as IFace2;
            var target=contact.GetTargetEntityAt(0,out targetCode) as IFace2;
            Check(sourceCode,"Read thermal contact source face");
            Check(targetCode,"Read thermal contact target face");
            string sourceInstance=AssemblyEntityInstance(source),targetInstance=AssemblyEntityInstance(target);
            Require(sourceInstance!=null && targetInstance!=null && sourceInstance!=targetInstance &&
                instances.ContainsKey(sourceInstance) && instances.ContainsKey(targetInstance),
                "The thermal contact faces must bind to distinct approved instances.");
            var report=new Dictionary<string,object> {
                {"ContactName",contact.ContactName},{"ContactSetType",contact.ContactSetType},{"Options",contact.Options},
                {"ResistanceType",contact.ResistanceType},{"ResistanceUnit",contact.ResistanceUnit},{"resistance_m2_K_W",resistance},
                {"source",ThermalAssemblyFace(doc,mesh,source,sourceCode)},{"target",ThermalAssemblyFace(doc,mesh,target,targetCode)}};
            if (remaining!=null) {
                var matches=remaining.Where(entry=>entry.pair.source.instance==sourceInstance && entry.pair.target.instance==targetInstance &&
                    sw.IsSame(entry.source,source)==1 && sw.IsSame(entry.target,target)==1).ToArray();
                Require(matches.Length==1 && Close(resistance,matches[0].pair.resistance),
                    "Native thermal interface does not match the approved source, target or resistance: "+contact.ContactName);
                Require(!assigned.Any(face=>sw.IsSame(face,source)==1 || sw.IsSame(face,target)==1),
                    "Independent thermal interfaces cannot reuse a selected face.");
                assigned.Add(source);
                assigned.Add(target);
                var matched=matches[0];
                remaining.Remove(matched);
                report.Add("name",matched.pair.name);
                report.Add("approved_source_face_id",matched.pair.source.id);
                report.Add("approved_target_face_id",matched.pair.target.id);
            }
            return report;
        }).ToArray();
    }

    static object ThermalAssemblyFace(IModelDoc2 doc, ICWMesh mesh, IFace2 face, int selectionCode) {
        var owner=AssemblyEntityOwner(face);
        Require(face!=null && owner!=null && face.IGetSurface().IsPlane(),"Expected an instance-qualified planar thermal face.");
        var plane=Numbers(face.IGetSurface().PlaneParams);
        Require(plane.Length==6,"Incomplete native thermal face plane.");
        return new { selection=ModalAssemblySelection(doc,face,selectionCode),instance=owner.Name2,
            area_m2=face.GetArea(),normal_global=AssemblyGlobalVector(Numbers(face.Normal),owner,false),
            point_global_m=AssemblyGlobalVector(plane.Skip(3).ToArray(),owner,true),
            native_node_ids=Nodes(mesh,face).Keys.OrderBy(id=>id).ToArray() };
    }

    static void ReadAssemblyThermalContact(string requestPath,string directory) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        Keys(request,"model model_sha256 configuration study component_sha256 component_instances cwr cwr_sha256","interfaces");
        string model=TextField(request,"model"),cwr=TextField(request,"cwr"),cwrDigest=TextField(request,"cwr_sha256");
        Require(Path.IsPathRooted(model) && AssemblyFileType(model,".sldasm") &&
                Path.IsPathRooted(cwr) && AssemblyFileType(cwr,".cwr"),"Expected absolute assembly and CWR paths.");
        var input=new AssemblyStaticInputs {model=Path.GetFullPath(model),model_hash=TextField(request,"model_sha256"),
            configuration=TextField(request,"configuration"),study=TextField(request,"study"),files=ModalComponentFiles(request),
            instances=ObjectAt(request["component_instances"],"component_instances")};
        Require(input.files.Keys.Concat(new[]{input.ModelFile}).Select(Path.GetFileName)
            .Distinct(StringComparer.OrdinalIgnoreCase).Count()==input.files.Count+1,"Approved documents must have distinct file names.");
        var interfaces=ApprovedThermalInterfaces(request,input);
        CheckModalFiles(input.model,input.model_hash,input.files);
        var graph=AssemblyDependencyGraph(input);
        var references=CheckStoredAssemblyReferences(Path.GetDirectoryName(input.model),graph,true);
        Require(SameDigest(Hash(cwr),cwrDigest),"Approved thermal CWR fingerprint differs.");
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            var instances=ModalAssemblyInstances(doc,input.files,input.instances);
            var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeThermal,
                input.study,input.configuration,item=>item.MeshType==(int)swsMeshType_e.swsMeshTypeSolid);
            var options=study.ThermalStudyOptions;
            Require(options.SolutionType==(int)swsThermalSolutionType_e.swsThermalSolutionTypeSteadyState,
                    "Expected a steady assembly thermal study.");
            string active=BoundStudyCwr(options.ResultFolder,input.model,input.study,cwr);
            VerifyStudyCwr(active,cwr,cwrDigest);
            var mesh=study.Mesh;
            Require(mesh.MeshState==(int)swsMeshState_e.swsMeshStateExistsAndCurrent &&
                mesh.Quality==(int)swsMeshQuality_e.swsMeshQualityHigh && mesh.NodeCount>0 && mesh.ElementCount>0,
                "Expected a current solid Tet10 mesh.");
            var manager=study.ContactManager;
            int globalType,globalOption;
            manager.GetGlobalContact(out globalType,out globalOption);
            Require(interfaces==null || (globalType==GlobalAssemblyFree && manager.ContactComponentCount==1),
                "Approved thermal interfaces require global free contact and no component overrides.");
            var contacts=ReadThermalResistancePairs(doc,mesh,manager,instances,interfaces);
            var bodies=new List<object>();
            for (int i=0;i<study.SolidManager.ComponentCount;i++) {
                int code;
                var component=study.SolidManager.GetComponentAt(i,out code);
                Check(code,"Read thermal study component");
                for (int j=0;j<component.SolidBodyCount;j++) {
                    var body=component.GetSolidBodyAt(j,out code);
                    Check(code,"Read thermal study body");
                    bodies.Add(new {instance=component.ComponentName,body.SolidBodyName,
                        material=SavedThermalMaterial(body.GetSolidBodyMaterial(),false)});
                }
            }
            var boundaries=new List<object>();
            var loads=study.LoadsAndRestraintsManager;
            for (int i=0;i<loads.Count;i++) {
                int code;
                var item=loads.GetLoadsAndRestraints(i,out code);
                Check(code,"Read thermal assembly boundary");
                var boundary=item as ICWTemperature;
                Require(boundary!=null && item.State==0 && item.EntityCount>0 &&
                    boundary.TemperatureType==(int)swsTemperatureType_e.swsTemperatureTypeFixed && !boundary.UseTimeCurve2,
                    "Expected constant fixed-temperature boundaries in this thermal contact readback.");
                double? kelvin=ThermalAmbientKelvin(boundary.TemperatureValue,boundary.Unit);
                Require(kelvin.HasValue && Finite(kelvin.Value) && kelvin.Value>=0,"Invalid absolute boundary temperature.");
                var faces=Enumerable.Range(0,item.EntityCount).Select(slot=>{
                    int selectionCode;
                    var face=item.GetEntityAt(slot,out selectionCode) as IFace2;
                    return ThermalAssemblyFace(doc,mesh,face,selectionCode);
                }).ToArray();
                boundaries.Add(new {item.Name,boundary.Unit,boundary.TemperatureValue,temperature_K=kelvin.Value,faces});
            }
            string nodes=Path.Combine(directory,"nodes.csv"),elements=Path.Combine(directory,"tet10.csv");
            ExportTet10Tables(mesh,ReadTet10NodeTable(mesh),nodes,elements);
            VerifyStudyCwr(active,cwr,cwrDigest);
            var report=ObjectAt(Json.DeserializeObject(Json.Serialize(new {schema_version=interfaces==null ? 1 : 2,model=input.model,
                model_sha256=input.model_hash,cwr=active,cwr_sha256=cwrDigest,study=study.Name,configuration=study.ConfigurationName,
                component_instances=instances,component_sha256=input.files,stored_references=references,frame="assembly_global",
                global_type=globalType,global_option=globalOption,component_contact_count=manager.ContactComponentCount,
                bodies,boundaries,
                mesh.NodeCount,mesh.ElementCount,tables=new {nodes_sha256=Hash(nodes),elements_sha256=Hash(elements)},
                result_object_available=study.Results!=null,native_solver_invoked=false,open_warning=warning,
                native_adapter_process_id=System.Diagnostics.Process.GetCurrentProcess().Id,
                approved_request_sha256=Hash(frozen)})),"thermal contact readback");
            report.Add(interfaces==null ? "contact" : "contacts",interfaces==null ? (object)contacts.Single() : contacts);
            Write(Path.Combine(directory,"assembly-thermal-contact.json"),report);
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
        Require(SameDigest(Hash(cwr),cwrDigest),"Thermal CWR changed after close.");
    }
}
