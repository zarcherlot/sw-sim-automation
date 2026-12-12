using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    static void InspectAssemblyCad(string requestPath, string directory) {
        string archived=Path.Combine(directory,"request.json");
        File.Copy(requestPath,archived);
        var request=ReadObject(archived);
        Keys(request,"model model_sha256 configuration component_sha256","include_weld_geometry");
        bool weldGeometry=request.ContainsKey("include_weld_geometry") && Equals(request["include_weld_geometry"],true);
        Require(!request.ContainsKey("include_weld_geometry") || request["include_weld_geometry"] is bool,
            "include_weld_geometry must be a Boolean.");
        string model=TextField(request,"model");
        Require(Path.IsPathRooted(model) && AssemblyFileType(model,".sldasm"),"Expected absolute SLDASM source.");
        var input=new AssemblyStaticInputs {model=Path.GetFullPath(model),model_hash=TextField(request,"model_sha256"),
            configuration=TextField(request,"configuration"),files=ModalComponentFiles(request)};
        Require(input.files.Keys.Concat(new[]{input.ModelFile}).Select(Path.GetFileName)
            .Distinct(StringComparer.OrdinalIgnoreCase).Count()==input.files.Count+1,
            "Approved documents must have distinct file names.");
        CheckModalFiles(input.model,input.model_hash,input.files);
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            Require(doc.ConfigurationManager.ActiveConfiguration.Name==input.configuration,"Assembly configuration differs.");
            if (weldGeometry) RequireWeldBodies(doc,true);
            var components=ActiveAssemblyComponents(doc);
            var instances=ModalAssemblyInstances(doc,input.files,null,components);
            input.instances=ObjectAt(Json.DeserializeObject(Json.Serialize(instances)),"component instances");
            var references=CheckStoredAssemblyReferences(Path.GetDirectoryName(input.model),AssemblyDependencyGraph(input),false);
            var manager=sim.ActiveDoc.StudyManager;
            var studies=Enumerable.Range(0,manager.StudyCount).Select(i=>{
                var study=manager.GetStudy(i);
                return new {study.Name,study.ConfigurationName,study.AnalysisType,study.MeshType};
            }).ToArray();
            var faces=components.Where(part=>AssemblyFileType(part.GetPathName(),".sldprt")).Select(part=>{
                object info;
                var bodies=part.GetBodies3((int)swBodyType_e.swSolidBody,out info) as Array;
                var sheets=weldGeometry ? part.GetBodies3((int)swBodyType_e.swSheetBody,out info) as Array : null;
                var solidFaces=(bodies==null ? new IBody2[0] : bodies.Cast<IBody2>()).SelectMany(Faces)
                    .Select(face=>new {face,body_type="solid"});
                var sheetFaces=(sheets==null ? new IBody2[0] : sheets.Cast<IBody2>()).SelectMany(Faces)
                    .Select(face=>new {face,body_type="sheet"});
                var boundary=solidFaces.Concat(sheetFaces).Select(entry=>{
                        var face=entry.face;
                        string faceId=AssemblyFaceId(doc,face);
                        Require(faceId!=null && AssemblyEntityInstance(face)==part.Name2,"Cannot bind an assembly CAD face.");
                        bool planar=face.IGetSurface().IsPlane();
                        var center=planar ? TrimmedFaceCentroid(face,true).Select(value=>value/1000).ToArray() : null;
                        var edges=planar ? face.GetEdges() as Array : null;
                        var circles=edges==null ? new object[0] : edges.Cast<IEdge>().Where(edge=>edge.IGetCurve().IsCircle())
                            .Select(edge=>AssemblyCircularEdge(doc,edge,part)).ToArray();
                        var report=new {face_id=faceId,planar,area_m2=face.GetArea(),
                            centroid_m=center==null ? null : AssemblyGlobalVector(center,part,true),
                            normal=planar ? AssemblyGlobalVector(Numbers(face.Normal),part,false) : null,circular_edges=circles};
                        if (!weldGeometry) return (object)report;
                        var geometry=ObjectAt(Json.DeserializeObject(Json.Serialize(report)),"assembly face geometry");
                        geometry.Add("body_type",entry.body_type);
                        geometry.Add("straight_edges",edges==null ? new object[0] : edges.Cast<IEdge>()
                            .Where(edge=>edge.IGetCurve().IsLine()).Select(edge=>SavedWeldEdge(doc,edge)).ToArray());
                        return geometry;
                    }).ToArray();
                return new {component=part.Name2,faces=boundary};
            }).ToArray();
            Write(Path.Combine(directory,"assembly-cad.json"),new {model=input.model,model_sha256=input.model_hash,
                configuration=input.configuration,component_sha256=input.files,component_instances=instances,
                stored_references=references,studies,faces,frame="assembly_global",open_warning=warning});
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
    }

    // Some saved planar surface features load without a cached sheet. Only refresh
    // empty, resolved components in memory. Require current mesh and original CWR for results.
    static void RequireWeldBodies(IModelDoc2 doc, bool allowRefresh) {
        foreach (var part in ActiveAssemblyComponents(doc).Where(c=>AssemblyFileType(c.GetPathName(),".sldprt"))) {
            Func<bool> populated=()=>{
                object info;
                var solid=part.GetBodies3((int)swBodyType_e.swSolidBody,out info) as Array;
                var sheet=part.GetBodies3((int)swBodyType_e.swSheetBody,out info) as Array;
                return (solid!=null && solid.Length>0) || (sheet!=null && sheet.Length>0);
            };
            if (populated()) continue;
            var source=part.GetModelDoc2() as IModelDoc2;
            Require(allowRefresh && source!=null && SameModalPath(part.GetPathName(),source.GetPathName())
                && source.ConfigurationManager.ActiveConfiguration.Name==part.ReferencedConfiguration,
                "Cannot refresh empty weld component in the approved configuration: "+part.Name2);
            Require(source.ForceRebuild3(false) && doc.ForceRebuild3(false) && populated(),
                "No usable geometry after in-memory weld component rebuild: "+part.Name2);
            Console.Error.WriteLine("Refreshed missing body cache in memory for "+part.Name2);
        }
    }

    static IFace2 ResolveNewAssemblyFace(IModelDoc2 doc, AssemblyCreationFace approved) {
        int status;
        var face=doc.Extension.GetObjectByPersistReference3(DecodeCadId(approved.id),out status) as IFace2;
        Require(status==0 && face!=null && AssemblyEntityInstance(face)==approved.instance,
            "CAD face does not resolve to the approved creation instance: "+approved.instance+" (status "+status+").");
        return face;
    }

    static void BindNewAssemblyDefinition(IModelDoc2 doc, NewAssemblyStaticInputs input,
                                          Dictionary<string,object> definition) {
        CheckNewAssemblyDefinition(input,definition,(saved,approved)=>{
            var actual=ResolveNewAssemblyFace(doc,new AssemblyCreationFace {id=saved,instance=approved.instance});
            Require(sw.IsSame(actual,ResolveNewAssemblyFace(doc,approved))==1,
                "Persisted boundary does not match the approved face on "+approved.instance);
        });
    }

    static void CheckAssemblyStudyAbsent(IModelDoc2 doc, AssemblyStaticInputs input) {
        Require(doc.ConfigurationManager.ActiveConfiguration.Name==input.configuration,"Assembly configuration differs.");
        var manager=sim.ActiveDoc.StudyManager;
        Require(!Enumerable.Range(0,manager.StudyCount).Any(i=>
            string.Equals(manager.GetStudy(i).Name,input.study,StringComparison.OrdinalIgnoreCase)),
            "The requested new study already exists.");
    }

    static void PrepareNewAssemblyStudy(IModelDoc2 doc, AssemblyStaticInputs input, string directory) {
        CheckAssemblyStudyAbsent(doc,input);
        var create=input.creation;
        var fixedFaces=create.fixed_faces.Select(face=>ResolveNewAssemblyFace(doc,face)).ToArray();
        var loadedFaces=create.face_forces.Select(load=>ResolveNewAssemblyFace(doc,load.Item1)).ToArray();
        var faces=fixedFaces.Concat(loadedFaces).ToArray();
        for (int i=0;i<faces.Length;i++)
            Require(faces.Take(i).All(face=>sw.IsSame(face,faces[i])!=1),
                "The new study requires distinct fixed and loaded faces.");
        var pairs=create.bonded_pairs.Select(pair=>Tuple.Create(ResolveNewAssemblyFace(doc,pair.Item1),
            ResolveNewAssemblyFace(doc,pair.Item2))).ToArray();
        int code;
        var study=sim.ActiveDoc.StudyManager.CreateNewStudy3(input.study,
            (int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic,(int)swsMeshType_e.swsMeshTypeSolid,out code);
        Write(Path.Combine(directory,"create-study.json"),new {code});
        Check(code,"Create pure solid assembly study");
        Require(study!=null && study.Name==input.study && study.ConfigurationName==input.configuration &&
            study.AnalysisType==(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic &&
            study.MeshType==(int)swsMeshType_e.swsMeshTypeSolid,"Actual new study identity differs.");
        var options=study.StaticStudyOptions;
        options.ResultFolder=directory;
        options.LargeDisplacement2=false;
        options.UseSoftSpring2=false;
        options.UseInertialRelief2=false;
        options.UseInPlaneEffect2=false;
        options.AdaptiveMethodType=0;
        options.ThermalResults=0;
        options.CheckFlowPressure2=false;
        options.ComputeFreeBodyForce2=true;
        study.Mesh.Quality=(int)swsMeshQuality_e.swsMeshQualityHigh;
        var solids=study.SolidManager;
        for (int i=0;i<solids.ComponentCount;i++) {
            var component=solids.GetComponentAt(i,out code);
            Check(code,"Read new study material component");
            for (int j=0;j<component.SolidBodyCount;j++) {
                var body=component.GetSolidBodyAt(j,out code);
                Check(code,"Read new study material body");
                SetLinearIsotropicMaterial(body,create.material);
            }
        }
        AddNewAssemblyBoundaries(doc,study,create);
        var contact=study.ContactManager;
        contact.SetGlobalContact(GlobalAssemblyFree,0);
        for (int i=0;i<pairs.Length;i++) {
            var set=contact.CreateContactSet(LocalAssemblyBonded,new object[]{pairs[i].Item1},new object[]{pairs[i].Item2},out code);
            Check(code,"Create bonded contact pair "+(i+1));
            Require(set!=null,"No native contact set was created.");
        }
        if (create.contact!=null) {
            options.IgnoreClearanceForSurfaceContact2=false;
            options.IncludeGlobalFriction2=false;
            var source=ResolveNewAssemblyFace(doc,create.contact.source);
            var target=ResolveNewAssemblyFace(doc,create.contact.target);
            Require(source.IGetSurface().IsPlane() && target.IGetSurface().IsPlane(),
                "The current no-penetration readback requires two planar contact faces.");
            var set=contact.CreateContactSet(LocalAssemblyNoPenetration,new object[]{source},new object[]{target},out code);
            Write(Path.Combine(directory,"create-contact.json"),new {code});
            Check(code,"Create no-penetration contact pair");
            Require(set!=null,"The native no-penetration set was not created.");
            set.ContactSetBeginEdit();
            set.Options=(int)swsNoPenetrationOption_e.swsNoPenetrationOptionSurfaceToSurface;
            set.IncludeFriction2=create.contact.coefficient>0;
            if (create.contact.coefficient>0) set.FrictionValue=create.contact.coefficient;
            int edit=set.ContactSetEndEdit();
            Write(Path.Combine(directory,"commit-contact.json"),new {code=edit});
            Check(edit,"Commit local surface contact");
        }
        AddAssemblyBolts(doc,study,create,directory);
        SaveAssemblyStaticCopy(doc,Path.Combine(directory,"save-created.json"));
    }
}
