using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    const int ModalSpringConnectorType=33;
    const int ModalElasticSupportType=35;

    sealed class ModalInstance {
        public string file { get; set; }
        public string configuration { get; set; }
        public double[] transform { get; set; }
    }

    static bool SameModalPath(string first, string second) {
        return string.Equals(Path.GetFullPath(first),Path.GetFullPath(second),StringComparison.OrdinalIgnoreCase);
    }

    static bool AssemblyFileType(string file, string extension) {
        return string.Equals(Path.GetExtension(file),extension,StringComparison.OrdinalIgnoreCase);
    }

    static string AssemblyRelativeFile(string value) {
        var segments=value.Replace('\\','/').Split('/');
        Require(segments.All(part=>part.Length>0 && part.IndexOfAny(Path.GetInvalidFileNameChars())<0 &&
            !part.EndsWith(".") && part==part.Trim()) &&
            (AssemblyFileType(value,".sldprt") || AssemblyFileType(value,".sldasm")),
            "Expected a relative SLDPRT or SLDASM path under the assembly directory: "+value);
        return string.Join("/",segments);
    }

    static Dictionary<string,string> ModalComponentFiles(Dictionary<string,object> request) {
        var files=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        foreach (var entry in ObjectAt(request["component_sha256"],"component_sha256")) {
            string file=AssemblyRelativeFile(entry.Key);
            Require(!files.ContainsKey(file),"Duplicate component path: "+entry.Key);
            var fingerprint=entry.Value as string;
            Require(SameDigest(fingerprint,fingerprint),"Invalid component SHA-256: "+entry.Key);
            files.Add(file,fingerprint);
        }
        Require(files.Count>0,"At least one approved component file is required.");
        return files;
    }

    static void CheckModalFiles(string model, string digest, Dictionary<string,string> files) {
        Require(SameDigest(Hash(model),digest),"Assembly fingerprint differs: "+model);
        foreach (var entry in files) {
            var path=Path.GetDirectoryName(model);
            foreach (var segment in entry.Key.Split('/')) {
                path=Path.Combine(path,segment);
                Require((File.GetAttributes(path) & FileAttributes.ReparsePoint)==0,
                    "Component paths must stay inside the approved assembly directory: "+entry.Key);
            }
            Require(!SameModalPath(path,model),"The root assembly cannot be listed as a component.");
            Require(SameDigest(Hash(path),entry.Value),"Component fingerprint differs: "+path);
        }
    }

    static IEnumerable<IComponent2> ActiveAssemblyComponents(IComponent2 assembly) {
        var children=assembly.GetChildren() as Array;
        if (children==null) yield break;
        foreach (var component in children.Cast<IComponent2>()) {
            if (component.IsSuppressed()) continue;
            yield return component;
            if (AssemblyFileType(component.GetPathName(),".sldasm")) {
                foreach (var child in ActiveAssemblyComponents(component)) yield return child;
            }
        }
    }

    static IComponent2[] ActiveAssemblyComponents(IModelDoc2 doc) {
        var root=doc.ConfigurationManager.ActiveConfiguration.GetRootComponent3(false) as IComponent2;
        Require(root!=null,"The active assembly configuration has no resolved component tree.");
        return ActiveAssemblyComponents(root).OrderBy(c=>c.Name2,StringComparer.Ordinal).ToArray();
    }

    static Dictionary<string,ModalInstance> ModalAssemblyInstances(IModelDoc2 doc, Dictionary<string,string> files,
            Dictionary<string,object> declared, IComponent2[] components=null) {
        string folder=Path.GetDirectoryName(Path.GetFullPath(doc.GetPathName())).TrimEnd('\\','/')+Path.DirectorySeparatorChar;
        var actual=new Dictionary<string,ModalInstance>(StringComparer.Ordinal);
        var usedFiles=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var component in components ?? ActiveAssemblyComponents(doc)) {
            string instance=component.Name2, path=component.GetPathName();
            var loaded=component.GetModelDoc2() as IModelDoc2;
            Require(!actual.ContainsKey(instance) && !component.IsVirtual && loaded!=null &&
                Path.IsPathRooted(path) && !string.IsNullOrEmpty(loaded.GetPathName()) &&
                SameModalPath(path,loaded.GetPathName()),
                "Unresolved or unsaved component instance: "+instance);
            path=Path.GetFullPath(path);
            Require(path.StartsWith(folder,StringComparison.OrdinalIgnoreCase),
                "Component loaded outside the approved assembly directory: "+instance+" -> "+path);
            string file=AssemblyRelativeFile(path.Substring(folder.Length));
            Require(files.ContainsKey(file),"Component path is not approved: "+instance+" -> "+file);
            string configuration=component.ReferencedConfiguration;
            var placementTransform=component.Transform2;
            Require(placementTransform!=null,"Missing component placement: "+instance);
            var transform=Numbers(placementTransform.ArrayData);
            Require(transform.Length==16 && transform.All(Finite),"Invalid component placement: "+instance);
            if (declared!=null) {
                Require(declared.ContainsKey(instance),"Unexpected component instance: "+instance);
                var expected=ObjectAt(declared[instance],"component instance");
                Keys(expected,"file configuration transform");
                NumberArray(expected["transform"],"transform",16);
                var placement=((IList)expected["transform"]).Cast<object>().Select(v=>Number(v,"transform"));
                Require(string.Equals(file,AssemblyRelativeFile(TextField(expected,"file")),StringComparison.OrdinalIgnoreCase) &&
                    configuration==TextField(expected,"configuration"),
                    "Component file or configuration differs: "+instance);
                Require(transform.Zip(placement,(a,b)=>Math.Abs(a-b)).All(d=>d<=1e-10),
                    "Component placement differs: "+instance);
            }
            actual.Add(instance,new ModalInstance {file=file,configuration=configuration,transform=transform});
            usedFiles.Add(file);
        }
        Require(actual.Values.Any(component=>AssemblyFileType(component.file,".sldprt")),
            "The active assembly configuration contains no resolved part instances.");
        Require(usedFiles.SetEquals(files.Keys),"Approved component files differ from the loaded file set.");
        Require(declared==null || declared.Count==actual.Count,"Approved component instance inventory differs.");
        return actual;
    }

    static IModelDoc2 OpenModalAssembly(string path, string configuration, bool readOnly, out int warning) {
        Require(sw.GetOpenDocumentByName(path)==null,"Close the assembly work copy before this operation.");
        int error=0;
        warning=0;
        int options=(int)(swOpenDocOptions_e.swOpenDocOptions_Silent |
            swOpenDocOptions_e.swOpenDocOptions_OverrideDefaultLoadLightweight);
        if (readOnly) options|=(int)swOpenDocOptions_e.swOpenDocOptions_ReadOnly;
        var doc=sw.OpenDoc6(path,(int)swDocumentTypes_e.swDocASSEMBLY,options,configuration,ref error,ref warning);
        Require(doc!=null,"Unable to open the saved assembly: "+error);
        try {
            Require(error==0 && SameModalPath(path,doc.GetPathName()),"SOLIDWORKS did not open the requested assembly.");
            var active=sw.ActivateDoc3(doc.GetTitle(),false,0,ref error) as IModelDoc2;
            Require(active!=null && SameModalPath(path,active.GetPathName()) && sim.ActiveDoc!=null,
                "The requested Simulation assembly is not active.");
            return active;
        } catch {
            if (SameModalPath(path,doc.GetPathName())) sw.CloseDoc(doc.GetTitle());
            throw;
        }
    }

    static object ModalAssemblySelection(IModelDoc2 doc, object entity, int code) {
        if (entity==null) return new {kind="null",selection_code=code};
        var owner=entity as IEntity;
        var component=owner==null ? null : owner.IGetComponent2();
        string instance=component==null ? null : component.Name2;
        var persist=doc.Extension.GetPersistReference3(entity) as byte[];
        var face=entity as IFace2;
        if (face!=null) {
            var surface=face.IGetSurface();
            bool planar=surface.IsPlane();
            var edges=(Array)face.GetEdges();
            var vertices=edges.Cast<IEdge>().SelectMany(edge=>new[]{edge.GetStartVertex(),edge.GetEndVertex()})
                .OfType<IVertex>().Select(vertex=>Numbers(vertex.GetPoint())).ToArray();
            return new {kind="face",selection_code=code,instance,persist,planar,area_m2=face.GetArea(),
                plane_raw_m=planar ? Numbers(surface.PlaneParams) : null,normal_raw=Numbers(face.Normal),
                box_raw_m=Numbers(face.GetBox()),vertices_raw_m=vertices};
        }
        var feature=entity as IFeature;
        if (feature!=null) {
            var plane=feature.GetSpecificFeature2() as IRefPlane;
            return new {kind="feature",selection_code=code,instance,persist,name=feature.Name,
                feature_type=feature.GetTypeName2(),transform=plane==null ? null : Numbers(plane.Transform.ArrayData)};
        }
        return new {kind="other",selection_code=code,instance,persist};
    }

    static object ModalAssemblyBoundaryParameters(IModelDoc2 doc, ICWLoadsAndRestraints entry) {
        if (entry.Type!=ModalSpringConnectorType) return SavedBoundaryParameters(doc,entry);
        var spring=entry as ICWSpringConnector;
        if (spring==null) return SavedBoundaryParameters(doc,entry);
        try {
            int forceSense, subtype;
            spring.GetSpringType(out forceSense,out subtype);
            int unit=spring.Unit;
            return new {kind="spring",unit_code=unit,unit=((swsUnit_e)unit).ToString(),
                stiffness_type=((swsStiffnessType_e)spring.StiffnessType).ToString(),
                normal_radial_stiffness=spring.NormalRadialStiffnessValue,
                tangential_shear_stiffness=spring.TangentialOrShearStiffnessValue,
                rotational_stiffness=spring.RotationalStiffnessValue,
                preload_force_type=spring.PreLoadForceType,preload_force=spring.PreLoadForceValue,
                force_sense=((swsSpringType_e)forceSense).ToString(),
                geometry_type=((swsSpringSubType_e)subtype).ToString()};
        } catch (COMException error) {
            return new {kind="spring_readback_unavailable",error.Message,error.HResult};
        }
    }

    static object ProbeModalSupportSelection(IModelDoc2 doc, ICWLoadsAndRestraints entry,
            Dictionary<string,ModalInstance> instances, List<object> selected) {
        // A saved elastic support can report zero generic entities and still resolve index zero.
        // This query establishes one face only. The typed count can fault on the same connector.
        try {
            int selectionCode;
            var face=entry.GetEntityAt(0,out selectionCode) as IFace2;
            var owner=face==null ? null : ((IEntity)face).IGetComponent2();
            if (owner==null || !instances.ContainsKey(owner.Name2))
                return new {index=0,status="no_bound_face",inventory_complete=false};
            selected.Add(ModalAssemblySelection(doc,face,selectionCode));
            return new {index=0,status="face_read_back",inventory_complete=false};
        } catch (COMException error) {
            return new {index=0,status="query_failed",inventory_complete=false,error.Message,error.HResult};
        }
    }

    static object ModalAssemblyDefinition(IModelDoc2 doc, ICWStudy study, Dictionary<string,ModalInstance> instances) {
        var materials=new List<object>();
        var solids=study.SolidManager;
        for (int i=0;i<solids.ComponentCount;i++) {
            int result;
            var component=solids.GetComponentAt(i,out result);
            Check(result,"Read modal assembly component");
            for (int j=0;j<component.SolidBodyCount;j++) {
                var body=component.GetSolidBodyAt(j,out result);
                Check(result,"Read modal assembly material");
                materials.Add(new {kind="solid",instance=component.ComponentName,body=body.SolidBodyName,
                    material=ModalMaterial(body.GetSolidBodyMaterial())});
            }
        }
        var items=study.LoadsAndRestraintsManager;
        var boundaries=new List<object>();
        for (int i=0;i<items.Count;i++) {
            int result, selectionCode;
            var entry=items.GetLoadsAndRestraints(i,out result);
            Check(result,"Read modal assembly boundary");
            var selected=new List<object>();
            int count=entry.EntityCount;
            for (int j=0;j<count;j++) {
                var entity=entry.GetEntityAt(j,out selectionCode);
                selected.Add(ModalAssemblySelection(doc,entity,selectionCode));
            }
            object reference=null;
            if (entry.Type==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint &&
                ((ICWRestraint)entry).RestraintType==(int)swsRestraintType_e.swsRestraintTypeReferenceGeometry) {
                var entity=entry.GetReferenceGeometry(out selectionCode);
                reference=ModalAssemblySelection(doc,entity,selectionCode);
            }
            object selectionProbe=count==0 && entry.Type==ModalElasticSupportType && entry.State==0
                ? ProbeModalSupportSelection(doc,entry,instances,selected) : null;
            boundaries.Add(new {entry.Name,entry.Type,entry.State,EntityCount=count,selected,reference,
                indexed_selection_probe=selectionProbe,parameters=ModalAssemblyBoundaryParameters(doc,entry)});
        }
        var contact=study.ContactManager;
        int contactType, contactOption;
        contact.GetGlobalContact(out contactType,out contactOption);
        var options=study.FrequencyStudyOptions;
        return new {study=study.Name,configuration=study.ConfigurationName,analysis_type=study.AnalysisType,
            mesh_type=study.MeshType,mesh_quality=study.Mesh.Quality,component_instances=instances,materials,boundaries,
            contact=new {global_type=contactType,global_option=contactOption,contact.ContactSetCount,contact.ContactComponentCount},
            options=new {options.NoOfFrequencies,options.ResultFolder,options.ThermalResults,options.UseSoftSpring2,
                options.UseLowerBoundFrequency2,options.LowerBoundFrequency,options.UpperBoundFrequency,
                options.FrequencyCapOption,options.CheckFlowPressure2,options.CheckDecouple,options.SolverType}};
    }

    static void ReadModalAssembly(string sourceRequest, string directory, ref string stage) {
        var archivedRequest=Path.Combine(directory,"request.json");
        File.Copy(sourceRequest,archivedRequest);
        var request=ReadObject(archivedRequest);
        string operation=TextField(request,"operation");
        const string baseFields="operation model model_sha256 component_sha256 study configuration";
        switch (operation) {
            case "inspect": Keys(request,baseFields,"component_instances"); break;
            case "mesh": Keys(request,baseFields+" component_instances mesh_scale","nominal_mesh_mm"); break;
            case "reopen": Keys(request,baseFields+" component_instances cwr cwr_sha256"); break;
            default: throw new InvalidDataException("Assembly modal operation must be inspect, mesh or reopen.");
        }
        string source=TextField(request,"model"), sourceHash=TextField(request,"model_sha256");
        string studyName=TextField(request,"study"), configuration=TextField(request,"configuration");
        Require(Path.IsPathRooted(source) && string.Equals(Path.GetExtension(source),".sldasm",StringComparison.OrdinalIgnoreCase),
            "Expected an absolute assembly path.");
        source=Path.GetFullPath(source);
        double scale=operation=="mesh" ? Number(request["mesh_scale"],"mesh_scale") : 1;
        Require(scale>0,"The mesh scale must be positive.");
        var files=ModalComponentFiles(request);
        var declared=request.ContainsKey("component_instances") ? ObjectAt(request["component_instances"],"component_instances") : null;
        CheckModalFiles(source,sourceHash,files);
        string model=source;
        if (operation!="reopen") {
            var work=Directory.CreateDirectory(Path.Combine(directory,"work")).FullName;
            model=Path.Combine(work,Path.GetFileName(source));
            File.Copy(source,model);
            File.SetAttributes(model,FileAttributes.Normal);
            foreach (string file in files.Keys) {
                string destination=Path.Combine(work,file);
                Directory.CreateDirectory(Path.GetDirectoryName(destination));
                File.Copy(Path.Combine(Path.GetDirectoryName(source),file),destination);
            }
            CheckModalFiles(model,sourceHash,files);
        }
        string cwr=null, cwrHash=null;
        object live=null, reopened=null;
        int openWarnings, reopenWarnings=0;
        stage="open assembly and verify instances";
        var doc=OpenModalAssembly(model,configuration,operation!="mesh",out openWarnings);
        string title=doc.GetTitle();
        try {
            var study=SelectAdvancedModeStudy(doc,studyName,configuration);
            var instances=ModalAssemblyInstances(doc,files,declared);
            Require(study.MeshType==0,"Expected a saved solid frequency study.");
            stage="read saved study definition";
            Write(Path.Combine(directory,"definition.json"),ModalAssemblyDefinition(doc,study,instances));
            if (operation=="mesh") {
                stage="mesh and save assembly";
                var options=study.FrequencyStudyOptions;
                options.ResultFolder=directory;
                Require(SameModalPath(options.ResultFolder,directory),"Assembly result folder readback differs.");
                var mesh=RemeshArchivedShell(study,request,scale,directory);
                Write(Path.Combine(directory,"mesh.json"),mesh);
                Check(mesh.code,"Mesh approved assembly");
                Require(mesh.nodes>0 && mesh.elements>0 && !mesh.failed,"The modal assembly mesh is empty.");
                int error=0, warning=0;
                bool saved=doc.Save3((int)swSaveAsOptions_e.swSaveAsOptions_Silent,ref error,ref warning);
                Write(Path.Combine(directory,"save.json"),new {saved,error,warning});
                Require(saved && error==0,"Could not save the modal assembly work copy.");
                live=ArchiveModalMesh(study.Mesh,Path.Combine(directory,"mesh-live"));
                cwr=Directory.GetFiles(directory,"*.cwr").Single();
            } else if (operation=="reopen") {
                stage="bind CWR and archive native mesh";
                cwr=TextField(request,"cwr");
                Require(Path.IsPathRooted(cwr),"Expected an absolute CWR path.");
                cwr=Path.GetFullPath(cwr);
                cwrHash=TextField(request,"cwr_sha256");
                VerifyStudyCwr(BoundStudyCwr(study.FrequencyStudyOptions.ResultFolder,model,studyName,cwr),cwr,cwrHash);
                reopened=ArchiveModalMesh(study.Mesh,Path.Combine(directory,"mesh-reopened"));
            }
        } finally { sw.CloseDoc(title); }
        string modelHash=Hash(model);
        if (operation=="mesh") {
            cwrHash=Hash(cwr);
            stage="reopen meshed assembly and verify instances";
            doc=OpenModalAssembly(model,configuration,true,out reopenWarnings);
            title=doc.GetTitle();
            try {
                var study=SelectAdvancedModeStudy(doc,studyName,configuration);
                var instances=ModalAssemblyInstances(doc,files,declared);
                Require(study.MeshType==0,"Reopened assembly mesh type differs.");
                stage="read reopened study definition";
                Write(Path.Combine(directory,"definition-reopened.json"),ModalAssemblyDefinition(doc,study,instances));
                stage="bind CWR and archive native mesh";
                VerifyStudyCwr(BoundStudyCwr(study.FrequencyStudyOptions.ResultFolder,model,studyName,cwr),cwr,cwrHash);
                reopened=ArchiveModalMesh(study.Mesh,Path.Combine(directory,"mesh-reopened"));
            } finally { sw.CloseDoc(title); }
            Require(SameJson(Json.DeserializeObject(Json.Serialize(live)),Json.DeserializeObject(Json.Serialize(reopened))),
                "Assembly mesh node or connectivity evidence differs on reopen.");
        } else Require(SameDigest(modelHash,sourceHash),"Read-only assembly operation changed the work copy.");
        Require(sw.GetOpenDocumentByName(model)==null,"The assembly work copy is still open.");
        CheckModalFiles(model,modelHash,files);
        CheckModalFiles(source,sourceHash,files);
        if (cwr!=null) Require(SameDigest(Hash(cwr),cwrHash),"Assembly CWR changed during readback.");
        Write(Path.Combine(directory,"assembly-modal-run.json"),new {operation,study=studyName,configuration,
            source_sha256=sourceHash,model,model_sha256=modelHash,component_sha256=files,cwr,cwr_sha256=cwrHash,
            open_warnings=openWarnings,reopen_warnings=reopenWarnings,native_solver_invoked=false,live,reopened});
    }

    static ICWLoadsAndRestraints[] AssemblyStaticBoundaries(ICWStudy study) {
        var manager=study.LoadsAndRestraintsManager;
        return Enumerable.Range(0,manager.Count).Select(index=>{
            int code;
            var item=manager.GetLoadsAndRestraints(index,out code);
            Check(code,"Read assembly boundary at index "+index);
            Require(item!=null,"Assembly boundary is unavailable at index "+index);
            return item;
        }).ToArray();
    }

    static string AssemblyFaceId(IModelDoc2 doc, IFace2 face) {
        var persist=doc.Extension.GetPersistReference3(face) as byte[];
        return persist==null || persist.Length==0 ? null : Convert.ToBase64String(persist);
    }

    static string AssemblyEntityInstance(object entity) {
        var owner=entity as IEntity;
        var component=owner==null ? null : owner.IGetComponent2();
        return component==null ? null : component.Name2;
    }

    static object AssemblyStaticBoundaryInventory(IModelDoc2 doc, ICWLoadsAndRestraints item) {
        var selections=new List<object>();
        int? count=null;
        try {
            count=item.EntityCount;
            for (int slot=0;slot<count.Value;slot++) {
                try {
                    int code;
                    var entity=item.GetEntityAt(slot,out code);
                    var face=entity as IFace2;
                    selections.Add(new {selection_index=slot,selection_code=code,component=AssemblyEntityInstance(entity),
                        face_id=face==null ? null : AssemblyFaceId(doc,face),
                        status=face!=null ? "face" : entity!=null ? "non_face" : "unavailable"});
                } catch (COMException error) {
                    selections.Add(new {selection_index=slot,status="query_failed",error.Message,error.HResult});
                }
            }
        } catch (COMException error) {
            return new {item.Name,item.Type,item.State,status="count_unavailable",error.Message,error.HResult};
        }
        return new {item.Name,item.Type,item.State,reported_entity_count=count,selections};
    }

    static object AssemblyStaticGeometry(IComponent2[] components, string digest, out object status) {
        try {
            var parts=components.Where(component=>AssemblyFileType(component.GetPathName(),".sldprt")).ToArray();
            var solids=new List<IBody2>();
            foreach (var component in parts) {
                object bodyInfo;
                var bodies=component.GetBodies3((int)swBodyType_e.swSolidBody,out bodyInfo) as Array;
                Require(bodies!=null && bodies.Length>0,"No solid CAD bodies were returned for "+component.Name2);
                solids.AddRange(bodies.Cast<IBody2>());
            }
            var identity=PartGeometryIdentity(solids.ToArray(),new IBody2[0],digest);
            string scope=parts.Length==components.Length ? "direct_instance_solid_boundaries" : "active_part_instance_solid_boundaries";
            status=new {status="read",scope,instances=parts.Length,bodies=solids.Count};
            return identity;
        } catch (Exception error) {
            if (!(error is COMException) && !(error is InvalidDataException)) throw;
            status=new {status="unavailable",error.Message,error.HResult};
            return null;
        }
    }

    static object[] AssemblyStaticFaceGroups(IModelDoc2 doc, ICWStudy study, ICWLoadsAndRestraints[] boundaries, object input,
             Dictionary<string,ModalInstance> instances, Dictionary<int,double[]> positions) {
        var list=input as IList;
        Require(list!=null && list.Count>0,"Provide the approved assembly face groups.");
        var used=new HashSet<Tuple<string,int,string>>();
        return list.Cast<object>().Select(raw=>{
            var request=ObjectAt(raw,"assembly face group");
            Keys(request,"item selection_index component","face_id selection_source");
            string name=TextField(request,"item"), instance=TextField(request,"component");
            double index=Number(request["selection_index"],"selection_index");
            Require(instances.ContainsKey(instance) && index>=0 && index<=int.MaxValue && index==Math.Truncate(index),
                    "Face group needs an approved instance and nonnegative integer selection index.");
            int slot=(int)index, status;
            Require(used.Add(Tuple.Create(name,slot,instance)),"Duplicate assembly face group.");
            string description=name+"["+slot+"] on "+instance;
            var matches=boundaries.Where(item=>item.Name==name).ToArray();
            bool hasId=request.ContainsKey("face_id");
            string source=request.ContainsKey("selection_source") ? TextField(request,"selection_source")
                : hasId && matches.Length==0 ? "cad_face" : "saved_study";
            Require(source=="saved_study" || source=="cad_face","Use selection_source saved_study or cad_face: "+description);
            IFace2 explicitFace=null;
            if (hasId) {
                explicitFace=doc.Extension.GetObjectByPersistReference3(DecodeCadId(TextField(request,"face_id")),out status) as IFace2;
                Require(status==0 && explicitFace!=null,"Assembly CAD face ID did not resolve: "+description);
            }
            IFace2 face;
            if (source=="saved_study") {
                var active=matches.Where(item=>item.State==0).ToArray();
                Require(active.Length==1 && slot<active[0].EntityCount,
                    "Expected a unique active assembly boundary and selection slot: "+description);
                face=active[0].GetEntityAt(slot,out status) as IFace2;
            } else {
                Require(hasId,"An independent geometry selection requires face_id: "+description);
                face=explicitFace;
            }
            Require(face!=null && AssemblyEntityInstance(face)==instance,
                "The face does not belong to the approved assembly instance: "+description);
            if (source=="saved_study" && hasId)
                Require(AssemblyEntityInstance(explicitFace)==instance && sw.IsSame(face,explicitFace)==1,
                    "The CAD face ID does not match the saved study selection: "+description);
            var persist=AssemblyFaceId(doc,face);
            Require(persist!=null,"Cannot persist the bound assembly face: "+description);
            var selected=Nodes(study.Mesh,face);
            Require(selected.All(node=>positions.ContainsKey(node.Key) &&
                    node.Value.Zip(positions[node.Key],Close).All(equal=>equal)),
                    "Face node IDs or coordinates differ from the reopened global mesh: "+description);
            return (object)new {item=name,selection_index=slot,component=instance,selection_source=source,
                ids=selected.Keys.OrderBy(id=>id).ToArray(),area_mm2=face.GetArea()*1e6,persist_ref=persist};
        }).ToArray();
    }

    static void ReadAssemblyStatic(string sourceRequest, string directory) {
        var archived=Path.Combine(directory,"request.json");
        File.Copy(sourceRequest,archived);
        var request=ReadObject(archived);
        Keys(request,"model model_sha256 component_sha256 study configuration",
            "component_instances cwr cwr_sha256 face_groups include_boundary_inventory");
        string model=TextField(request,"model"), modelHash=TextField(request,"model_sha256");
        string name=TextField(request,"study"), config=TextField(request,"configuration");
        bool fields=request.ContainsKey("cwr");
        Require(fields==request.ContainsKey("cwr_sha256") && (fields || !request.ContainsKey("face_groups")),
                "Provide the CWR and its digest for field and mesh-node readback.");
        Require(Path.IsPathRooted(model) && Path.GetExtension(model).Equals(".sldasm",StringComparison.OrdinalIgnoreCase),
                "Expected an absolute saved SLDASM path.");
        model=Path.GetFullPath(model);
        string cwr=fields ? TextField(request,"cwr") : null, cwrHash=fields ? TextField(request,"cwr_sha256") : null;
        Require(!fields || (Path.IsPathRooted(cwr) && Path.GetExtension(cwr).Equals(".cwr",StringComparison.OrdinalIgnoreCase)
                           && SameDigest(Hash(cwr),cwrHash)),"Expected the approved assembly CWR and its SHA-256.");
        var files=ModalComponentFiles(request);
        CheckModalFiles(model,modelHash,files);
        var declared=request.ContainsKey("component_instances") ? ObjectAt(request["component_instances"],"component_instances") : null;
        Require(!fields || declared!=null,"Field readback requires the approved assembly instance inventory.");
        bool includeBoundaries=SolidFieldsFlag(request,"include_boundary_inventory");
        int warning;
        var previous=sw.IActiveDoc2;
        var doc=OpenModalAssembly(model,config,true,out warning);
        object readback;
        try {
            var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic,name,config);
            var options=study.StaticStudyOptions;
            Require(study.MeshType==(int)swsMeshType_e.swsMeshTypeSolid && !options.LargeDisplacement2,
                    "This readback requires saved small-displacement assembly solids.");
            var components=ActiveAssemblyComponents(doc);
            var instances=ModalAssemblyInstances(doc,files,declared,components);
            object geometryStatus;
            var geometry=AssemblyStaticGeometry(components,modelHash,out geometryStatus);
            var boundaries=includeBoundaries || request.ContainsKey("face_groups") ? AssemblyStaticBoundaries(study) : null;
            var inventory=includeBoundaries ? boundaries.Select(item=>AssemblyStaticBoundaryInventory(doc,item)).ToArray() : null;
            object results=null;
            if (fields) {
                string active=BoundStudyCwr(options.ResultFolder,model,name,cwr);
                VerifyStudyCwr(active,cwr,cwrHash);
                var mesh=study.Mesh;
                Require(mesh.Quality==(int)swsMeshQuality_e.swsMeshQualityHigh && study.Results!=null,
                        "Field transfer requires reopened solid Tet10 results.");
                var coordinates=ReadTet10NodeTable(mesh);
                var positions=ArchiveShellRows(coordinates,4).ToDictionary(row=>PositiveMeshIndex(row[0]),row=>row.Skip(1).ToArray());
                ExportTet10Tables(mesh,coordinates,Path.Combine(directory,"nodes.csv"),Path.Combine(directory,"tet10.csv"));
                ExportTet10NodalField(Path.Combine(directory,"displacements.csv"),"id,ux_mm,uy_mm,uz_mm",positions,
                    ReadSolidNodalDisplacementData(study),5,1,2,3);
                var tables=new Dictionary<string,object> {
                    {"nodes",NativeFileReference(directory,"nodes.csv")}, {"elements",NativeFileReference(directory,"tet10.csv")},
                    {"displacements",NativeFileReference(directory,"displacements.csv")}
                };
                if (request.ContainsKey("face_groups")) {
                    var groups=AssemblyStaticFaceGroups(doc,study,boundaries,request["face_groups"],instances,positions);
                    Write(Path.Combine(directory,"face-node-groups.json"),new {nodes=mesh.NodeCount,elements=mesh.ElementCount,
                        selection_node_sets=groups});
                    tables.Add("selection_sets",NativeFileReference(directory,"face-node-groups.json"));
                }
                VerifyStudyCwr(active,cwr,cwrHash);
                results=new {nodes=mesh.NodeCount,elements=mesh.ElementCount,result_step=1,frame="model_global",
                    active_cwr=active,active_cwr_sha256=cwrHash.ToLowerInvariant(),tables};
            }
            readback=new {schema_version=1,model,model_sha256=modelHash,cwr,cwr_sha256=cwrHash,study=study.Name,
                configuration=study.ConfigurationName,study.AnalysisType,study.MeshType,component_sha256=files,
                component_instances=instances,geometry_identity=geometry,geometry_readback=geometryStatus,
                boundary_inventory=inventory,open_warning=warning,native_solver_invoked=false,results};
        } finally {
            sw.CloseDoc(doc.GetTitle());
            if(previous!=null) {
                int error=0;
                sw.ActivateDoc3(previous.GetTitle(),false,0,ref error);
            }
        }
        CheckModalFiles(model,modelHash,files);
        Require(!fields || SameDigest(Hash(cwr),cwrHash),"The assembly CWR changed during readback.");
        Write(Path.Combine(directory,"assembly-static.json"),readback);
    }

    static partial void RunModalAssemblyAction(string action, string path, string directory, ref bool handled) {
        if (action=="read-assembly-static") {
            handled=true;
            ReadAssemblyStatic(path,directory);
            return;
        }
        if (action!="modal-assembly") return;
        handled=true;
        string stage="read approved request";
        try {
            ReadModalAssembly(path,directory,ref stage);
        } catch (Exception error) {
            Write(Path.Combine(directory,"failure.json"),new {stage,error.Message,error.HResult});
            throw;
        }
    }
}
