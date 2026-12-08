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

    static Dictionary<string,string> ModalComponentFiles(Dictionary<string,object> request) {
        var files=new Dictionary<string,string>(StringComparer.OrdinalIgnoreCase);
        foreach (var entry in ObjectAt(request["component_sha256"],"component_sha256")) {
            Require(Path.GetFileName(entry.Key)==entry.Key &&
                string.Equals(Path.GetExtension(entry.Key),".sldprt",StringComparison.OrdinalIgnoreCase),
                "Component fingerprints must be keyed by local part file name.");
            Require(!files.ContainsKey(entry.Key),"Duplicate component file name: "+entry.Key);
            var fingerprint=entry.Value as string;
            Require(SameDigest(fingerprint,fingerprint),"Invalid component SHA-256: "+entry.Key);
            files.Add(entry.Key,fingerprint);
        }
        Require(files.Count>0,"At least one approved component file is required.");
        return files;
    }

    static void CheckModalFiles(string model, string digest, Dictionary<string,string> files) {
        Require(SameDigest(Hash(model),digest),"Assembly fingerprint differs: "+model);
        foreach (var entry in files) {
            var path=Path.Combine(Path.GetDirectoryName(model),entry.Key);
            Require(SameDigest(Hash(path),entry.Value),"Component fingerprint differs: "+path);
        }
    }

    static Dictionary<string,ModalInstance> ModalAssemblyInstances(IModelDoc2 doc, Dictionary<string,string> files,
            Dictionary<string,object> declared) {
        var raw=((IAssemblyDoc)doc).GetComponents(true) as Array;
        Require(raw!=null,"The assembly has no resolved part instances.");
        var folder=Path.GetDirectoryName(doc.GetPathName());
        var actual=new Dictionary<string,ModalInstance>(StringComparer.Ordinal);
        var usedFiles=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var component in raw.Cast<IComponent2>().OrderBy(c=>c.Name2,StringComparer.Ordinal)) {
            string instance=component.Name2, path=component.GetPathName();
            string file=Path.GetFileName(path), configuration=component.ReferencedConfiguration;
            var loaded=component.GetModelDoc2() as IModelDoc2;
            Require(!actual.ContainsKey(instance) && !component.IsSuppressed() && loaded!=null &&
                !string.IsNullOrWhiteSpace(file) && files.ContainsKey(file) &&
                SameModalPath(path,Path.Combine(folder,file)) && SameModalPath(path,loaded.GetPathName()),
                "Unapproved or unresolved component instance: "+instance);
            var transform=Numbers(component.Transform2.ArrayData);
            Require(transform.Length==16 && transform.All(Finite),"Invalid component placement: "+instance);
            if (declared!=null) {
                Require(declared.ContainsKey(instance),"Unexpected component instance: "+instance);
                var expected=ObjectAt(declared[instance],"component instance");
                Keys(expected,"file configuration transform");
                NumberArray(expected["transform"],"transform",16);
                var placement=((IList)expected["transform"]).Cast<object>().Select(v=>Number(v,"transform"));
                Require(string.Equals(file,TextField(expected,"file"),StringComparison.OrdinalIgnoreCase) &&
                    configuration==TextField(expected,"configuration"),
                    "Component file or configuration differs: "+instance);
                Require(transform.Zip(placement,(a,b)=>Math.Abs(a-b)).All(d=>d<=1e-10),
                    "Component placement differs: "+instance);
            }
            actual.Add(instance,new ModalInstance {file=file,configuration=configuration,transform=transform});
            usedFiles.Add(file);
        }
        Require(usedFiles.SetEquals(files.Keys),"Approved component files differ from the loaded file set.");
        Require(declared==null || declared.Count==actual.Count,"Approved component instance inventory differs.");
        return actual;
    }

    static IModelDoc2 OpenModalAssembly(string path, bool readOnly, out int warning) {
        Require(sw.GetOpenDocumentByName(path)==null,"Close the assembly work copy before this operation.");
        int error=0;
        warning=0;
        int options=(int)swOpenDocOptions_e.swOpenDocOptions_Silent;
        if (readOnly) options|=(int)swOpenDocOptions_e.swOpenDocOptions_ReadOnly;
        var doc=sw.OpenDoc6(path,(int)swDocumentTypes_e.swDocASSEMBLY,options,"",ref error,ref warning);
        Require(doc!=null,"Unable to open modal assembly: "+error);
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
            foreach (string file in files.Keys)
                File.Copy(Path.Combine(Path.GetDirectoryName(source),file),Path.Combine(work,file));
            CheckModalFiles(model,sourceHash,files);
        }
        string cwr=null, cwrHash=null;
        object live=null, reopened=null;
        int openWarnings, reopenWarnings=0;
        stage="open assembly and verify instances";
        var doc=OpenModalAssembly(model,operation!="mesh",out openWarnings);
        string title=doc.GetTitle();
        try {
            var instances=ModalAssemblyInstances(doc,files,declared);
            var study=SelectAdvancedModeStudy(doc,studyName,configuration);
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
            doc=OpenModalAssembly(model,true,out reopenWarnings);
            title=doc.GetTitle();
            try {
                var instances=ModalAssemblyInstances(doc,files,declared);
                var study=SelectAdvancedModeStudy(doc,studyName,configuration);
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

    static partial void RunModalAssemblyAction(string action, string path, string directory, ref bool handled) {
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
