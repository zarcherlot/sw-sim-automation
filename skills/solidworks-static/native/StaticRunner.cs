using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    static object NativeFileReference(string directory, string name) {
        return new {path=name.Replace('\\','/'),sha256=Hash(Path.Combine(directory,name))};
    }

    static ISldWorks sw;
    static ICosmosWorks sim;
    // The optional solid-face module is included by the installed launcher.
    static partial void RunSolidFaceAction(string action, string path, string dir, ref bool handled);
    static partial void RunModalAssemblyAction(string action, string path, string dir, ref bool handled);
    static partial void RunAssemblyStaticAction(string action, string path, string dir, ref bool handled);
    static void Check(int error, string stage) { Require(error == 0, stage + " returned " + error); }
    static double[] Numbers(object a) {
        Require(a is Array, "Simulation returned no numerical array.");
        return ((Array)a).Cast<object>().Select(Convert.ToDouble).ToArray();
    }
    static IModelDoc2 ActivateByPath(IModelDoc2 doc,string path,bool needSimulation) {
        int code=0;
        Func<IModelDoc2,bool> matches=item=>item!=null && !string.IsNullOrEmpty(item.GetPathName()) &&
            string.Equals(Path.GetFullPath(item.GetPathName()),Path.GetFullPath(path),StringComparison.OrdinalIgnoreCase);
        Require(matches(doc),"The opened document differs from the approved path.");
        sw.ActivateDoc3(doc.GetTitle(),false,0,ref code);
        if (!matches(sw.IActiveDoc2)) sw.ActivateDoc3(Path.GetFileName(path),false,0,ref code);
        var wait=System.Diagnostics.Stopwatch.StartNew();
        while (wait.ElapsedMilliseconds<15000) {
            var current=sw.IActiveDoc2;
            if (matches(current) && (!needSimulation || sim.ActiveDoc!=null)) return current;
            if (current!=null && !matches(current)) break;
            Thread.Sleep(100);
        }
        throw new InvalidOperationException("Cannot activate the approved native document or its Simulation study. Code "+
            code+", actual "+(sw.IActiveDoc2==null ? "none" : sw.IActiveDoc2.GetPathName()));
    }

    static IModelDoc2 OpenCadPart(string path, bool readOnly, out bool owned) {
        path = Path.GetFullPath(path);
        int errors=0, warnings=0;
        var doc=(IModelDoc2)sw.GetOpenDocumentByName(path);
        owned = doc == null;
        Require(owned || !readOnly, "Readback requires an unopened saved part. Close the document before retrying: " + path);
        if (owned) doc=sw.OpenDoc6(path,1,readOnly ? 3 : 1,"",ref errors,ref warnings);
        Require(doc!=null, "Open part failed " + errors);
        string openedPath=doc.GetPathName();
        Require(!string.IsNullOrEmpty(openedPath) &&
            string.Equals(Path.GetFullPath(openedPath),path,StringComparison.OrdinalIgnoreCase),"Opened part path mismatch.");
        try {
            return ActivateByPath(doc,path,false);
        } catch {
            if (owned) sw.CloseDoc(doc.GetTitle());
            throw;
        }
    }
    static IModelDoc2 OpenPart(string path, bool readOnly, out bool owned) {
        Require(sim!=null, "SOLIDWORKS Simulation add-in unavailable.");
        var doc=OpenCadPart(path,readOnly,out owned);
        try {
            return sim.ActiveDoc!=null ? doc : ActivateByPath(doc,path,true);
        } catch {
            if (owned) sw.CloseDoc(doc.GetTitle());
            throw;
        }
    }
    static IBody2[] Bodies(IModelDoc2 model) {
        var bodies=((IPartDoc)model).GetBodies2(0,false) as Array;
        return bodies==null ? new IBody2[0] : bodies.Cast<IBody2>().ToArray();
    }
    static IFace2[] Faces(IBody2 b) { return ((Array)b.GetFaces()).Cast<IFace2>().ToArray(); }
    static double ExtremeCoordinate(IBody2 body,int axis,int sign) {
        var dir=new double[3]; dir[axis]=sign;
        double x,y,z;
        Require(body.GetExtremePoint(dir[0],dir[1],dir[2],out x,out y,out z), "Body extent unavailable.");
        return new[]{x,y,z}[axis];
    }
    static IFace2 Resolve(IBody2 body, FaceRule rule) {
        int a=Axis(rule.axis);
        int sign=rule.side=="max" ? 1 : -1;
        double coordinate=ExtremeCoordinate(body,a,sign);
        var matches=Faces(body).Where(f=>{
            if (!f.IGetSurface().IsPlane()) return false;
            double[] n=Numbers(f.Normal), p=Numbers(f.IGetSurface().PlaneParams);
            return n.Length==3 && sign*n[a]>1-1e-8 && Math.Abs(p[3+a]-coordinate)<1e-8;
        }).ToArray();
        Require(matches.Length==1, "Face selection "+rule.axis+"/"+rule.side+" matched "+matches.Length+" faces.");
        return matches[0];
    }
    static IFace2 ResolveFaceId(IModelDoc2 doc, IFace2[] faces, string id) {
        int status;
        var entity = doc.Extension.GetObjectByPersistReference3(DecodeCadId(id),out status) as IFace2;
        Require(status == 0 && entity != null && faces.Any(face => sw.IsSame(face,entity) == 1),
                "A CAD face ID does not resolve on the selected body and configuration.");
        return entity;
    }
    static IFace2[] ResolveFaces(IModelDoc2 doc, IBody2 body, FaceRule rule) {
        if (rule.face_ids == null) return new[]{Resolve(body,rule)};
        var faces = Faces(body);
        var region = new List<IFace2>();
        foreach (var id in rule.face_ids) {
            var entity=ResolveFaceId(doc,faces,id);
            Require(!region.Any(face => sw.IsSame(face,entity) == 1),"CAD face IDs resolve to the same face.");
            region.Add(entity);
        }
        return region.ToArray();
    }
    static double[] RegionBox(IFace2[] faces) {
        var bounds = faces.Select(face => Numbers(face.GetBox())).ToArray();
        return Enumerable.Range(0,3).Select(i => bounds.Min(box => box[i]))
            .Concat(Enumerable.Range(3,3).Select(i => bounds.Max(box => box[i]))).ToArray();
    }
    static IFeature GlobalXY(IModelDoc2 doc) {
        for(var f=doc.IFirstFeature(); f!=null; f=f.IGetNextFeature()) {
            if(f.GetTypeName2()!="RefPlane") continue;
            var plane=(IRefPlane)f.GetSpecificFeature2();
            var t=Numbers(plane.Transform.ArrayData);
            if(t.Length>=13 && Enumerable.Range(0,9).All(i=>Math.Abs(t[i]-(i%4==0?1:0))<1e-9)
               && Enumerable.Range(9,3).All(i=>Math.Abs(t[i])<1e-9)) return f;
        }
        throw new InvalidOperationException("Global XY reference plane unavailable.");
    }
    static MaterialInput Material(ICWStudy study, MaterialInput requested) {
        int e;
        var c=study.SolidManager.GetComponentAt(0,out e); Check(e,"Get component");
        var b=c.GetSolidBodyAt(0,out e); Check(e,"Get simulation body");
        var m=b.GetDefaultMaterial();
        m.MaterialUnits=0; m.ModelType=0; m.MaterialName=requested.name;
        m.SetPropertyByName2("EX",requested.young_pa,false);
        m.SetPropertyByName2("NUXY",requested.poisson,false);
        m.SetPropertyByName2("DENS",requested.density_kg_m3,false);
        Check(b.SetSolidBodyMaterial(m),"Set material");
        m=b.GetSolidBodyMaterial(); bool curve;
        var saved=new MaterialInput {name=m.MaterialName,young_pa=m.GetPropertyByName2(0,"EX",out curve),poisson=m.GetPropertyByName2(0,"NUXY",out curve),density_kg_m3=m.GetPropertyByName2(0,"DENS",out curve)};
        Require(m.ModelType==0 && Math.Abs(saved.young_pa/requested.young_pa-1)<1e-7 && Math.Abs(saved.poisson-requested.poisson)<1e-8 && Math.Abs(saved.density_kg_m3/requested.density_kg_m3-1)<1e-7, "Material readback differs.");
        return saved;
    }
    static double[] Bind(ICWStudy study, IModelDoc2 doc, IFace2[] faces, double[] acc) {
        var lm=study.LoadsAndRestraintsManager;
        AddFaceForceSupport(lm,faces);
        ReadFaceForceBoundaries(lm,faces,0);
        return SetUniformGravity(study,doc,acc);
    }
    static double[] SetUniformGravity(ICWStudy study,IModelDoc2 doc,double[] acc) {
        var lm=study.LoadsAndRestraintsManager;
        int e,selection;
        var basis=GlobalXY(doc);
        var gravity=lm.AddGravity(basis,out e); Check(e,"Add gravity");
        gravity.GravityBeginEdit(); gravity.Unit=0;
        gravity.SetGravitationalAcclerationValues(acc[0],acc[1],acc[2]);
        Check(gravity.GravityEndEdit(),"Set gravity");
        var gItem=(ICWLoadsAndRestraints)gravity;
        var refPlane=gItem.GetReferenceGeometry(out selection);
        Require(refPlane!=null && sw.IsSame(basis,refPlane)==1, "Gravity basis mismatch.");
        double gx,gy,gz; gravity.GetGravitationalAcclerationValues(out gx,out gy,out gz);
        var g=new[]{gx,gy,gz};
        Require(lm.Count==2 && gravity.Unit==0 && g.Zip(acc,(v,w)=>Math.Abs(v-w)).All(d=>d<1e-8), "Gravity readback differs: "+string.Join(",",g));
        return g;
    }
    static Dictionary<int,double[]> Nodes(ICWMesh mesh, IFace2 face) {
        int count;
        var values=Numbers(mesh.GetNodeDataFromEntity(face,out count));
        Require(count>0 && values.Length==count*4 && values.All(Finite), "Unexpected face node layout: "+count+"/"+values.Length);
        var nodes=new Dictionary<int,double[]>();
        for(int i=0;i<values.Length;i+=4) nodes.Add(PositiveMeshIndex(values[i]),new[]{values[i+1],values[i+2],values[i+3]});
        return nodes;
    }
    static Dictionary<int,double[]> RegionNodes(ICWMesh mesh, IFace2[] faces) {
        var nodes = new Dictionary<int,double[]>();
        foreach (var face in faces)
            foreach (var row in Nodes(mesh,face)) {
                double[] previous;
                Require(!nodes.TryGetValue(row.Key,out previous) || previous.SequenceEqual(row.Value),
                        "One mesh node has incompatible face coordinates.");
                nodes[row.Key] = row.Value;
            }
        return nodes;
    }
    static Measurement Read(ICWStudy study, IFace2[] clamp, IFace2[] probe, Request r) {
        var end=RegionNodes(study.Mesh,probe);
        var fixedIds=RegionNodes(study.Mesh,clamp);
        int e, a=r.component=="projection"?-1:Axis(r.component);
        var res=study.Results; Require(res!=null, "Missing native results.");
        var u=Numbers(res.GetTranslationalDisplacement(1,null,0,out e)); Check(e,"Read displacements");
        Require(u.Length%5==0, "Unexpected displacement layout.");
        var value=new Measurement {face_nodes=end.Count,reaction_N=new double[3]};
        double best=r.extreme=="min"?double.PositiveInfinity:double.NegativeInfinity;
        var seen=new HashSet<int>();
        for(int i=0;i<u.Length;i+=5) {
            int n=(int)u[i]; if(!end.ContainsKey(n)) continue;
            double v=a>=0?u[i+1+a]:Enumerable.Range(0,3).Sum(j=>u[i+1+j]*r.direction[j]);
            Require(Finite(v) && seen.Add(n),"Invalid or duplicate displacement.");
            if(r.extreme=="min" ? v<best : v>best) {best=v;value.node=n;value.node_xyz_m=end[n];}
        }
        Require(seen.Count==end.Count && Finite(best),"Incomplete probe field."); value.value_mm=best;
        var forces=Numbers(res.GetReactionForcesAndMoments(1,null,0,out e)); Check(e,"Read reactions");
        Require(forces.Length%9==0,"Unexpected nodal reaction layout: "+forces.Length);
        var supports=new HashSet<int>();
        for(int i=0;i<forces.Length;i+=9) {
            int n=(int)forces[i]; if(!fixedIds.ContainsKey(n)) continue;
            Require(supports.Add(n),"Duplicate reaction node.");
            for(int j=0;j<3;j++) value.reaction_N[j]+=forces[i+1+j];
        }
        Require(supports.Count==fixedIds.Count && value.reaction_N.All(Finite), "Incomplete reaction field.");
        return value;
    }
    static void ArchiveSolverLogs(string directory, bool includePerformance=false) {
        var logs=Directory.CreateDirectory(Path.Combine(directory,"solver-logs"));
        foreach (var file in Directory.EnumerateFiles(directory)) {
            var ext=Path.GetExtension(file).ToUpperInvariant();
            string name=Path.GetFileName(file);
            if (ext==".OUT" || ext==".LOG" || ext==".GSZ" ||
                (includePerformance && (name.EndsWith("-BenchMark-Solver.txt",StringComparison.OrdinalIgnoreCase) ||
                name.Equals("PerformanceLog.txt",StringComparison.OrdinalIgnoreCase))))
                File.Copy(file,Path.Combine(logs.FullName,Path.GetFileName(file)));
        }
    }

    static Level SolveLevel(Request r,string directory,double size,string inputHash,string requestHash) {
        Directory.CreateDirectory(directory);
        var row=new Level {element_size_mm=size,study="Static",model=Path.Combine(directory,"work_"+Guid.NewGuid().ToString("N").Substring(0,12)+".sldprt")};
        File.Copy(r.model,row.model);
        row.input_sha256=Hash(row.model); row.request_sha256=requestHash;
        Require(row.input_sha256==inputHash,"Input changed before this level.");
        File.SetAttributes(row.model,FileAttributes.Normal);
        bool owned;
        var doc=OpenPart(row.model,false,out owned);
        try {
            var configs=((Array)doc.GetConfigurationNames()).Cast<string>().ToArray();
            Require(configs.Length==1 || !string.IsNullOrWhiteSpace(r.configuration),"Specify the target configuration for a multi-configuration part.");
            if(!string.IsNullOrWhiteSpace(r.configuration)) {
                Require(configs.Contains(r.configuration) && (doc.ConfigurationManager.ActiveConfiguration.Name==r.configuration || doc.ShowConfiguration2(r.configuration)),"Requested configuration is unavailable.");
            }
            var sm=sim.ActiveDoc.StudyManager;
            Require(sm.StudyCount==0,"New-study mode expects a part with zero studies.");
            var bodies=Bodies(doc); Require(bodies.Length==1,"Exactly one solid body required.");
            var b=bodies[0]; var fixedFace=ResolveFaces(doc,b,r.fixed_face); var probe=ResolveFaces(doc,b,r.response_face);
            Require(!fixedFace.Any(f=>probe.Any(p=>sw.IsSame(f,p)==1)),"Fixed and measurement faces intersect in CAD face identity.");
            row.volume_m3=Numbers(b.GetMassProperties(1))[3]; Require(row.volume_m3>0,"Invalid volume.");
            row.fixed_area_m2=fixedFace.Sum(face=>face.GetArea()); row.response_area_m2=probe.Sum(face=>face.GetArea());
            row.fixed_box_m=RegionBox(fixedFace); row.response_box_m=RegionBox(probe);
            row.fixed_face_ids=r.fixed_face.face_ids; row.response_face_ids=r.response_face.face_ids;
            int e,w=0;
            var study=sm.CreateNewStudy3(row.study,0,0,out e); Check(e,"Create static study");
            var options=study.StaticStudyOptions;
            options.LargeDisplacement2=false; options.UseInertialRelief2=false; options.UseSoftSpring2=false;
            row.large_displacement=options.LargeDisplacement2; row.inertial_relief=options.UseInertialRelief2; row.soft_spring=options.UseSoftSpring2;
            Require(!row.large_displacement && !row.inertial_relief && !row.soft_spring,"Static study options mismatch.");
            options.ResultFolder=directory;
            row.material_readback=Material(study,r.material);
            row.gravity_m_s2=Bind(study,doc,fixedFace,r.gravity_m_s2);
            row.body_force_N=BodyForce(row);
            var mesh=study.Mesh; mesh.MesherType=0; mesh.Quality=1;
            Check(study.CreateMesh(0,size,size*0.05),"Mesh");
            row.mesh_quality=mesh.Quality; row.nodes=mesh.NodeCount; row.elements=mesh.ElementCount;
            Require(row.nodes>0 && row.elements>0 && row.mesh_quality==1 && !mesh.IsMeshFailed2,"Mesh invalid.");
            Console.Error.WriteLine("Solving "+size+" mm, "+row.elements+" elements");
            row.solver_code=study.RunAnalysis(); Check(row.solver_code,"Native solver");
            ArchiveSolverLogs(directory);
            row.live=Read(study,fixedFace,probe,r);
            row.force_residual_ratio=ForceRatio(row.live.reaction_N,row.body_force_N);
            e=0; Require(doc.Save3(1,ref e,ref w) && e==0,"Saving study failed "+e);
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        var files=Directory.GetFiles(directory,"*.cwr",SearchOption.AllDirectories);
        Require(files.Length==1 && new FileInfo(files[0]).Length>0,"Expected one new CWR in the run directory.");
        row.cwr=files[0]; row.cwr_sha256=Hash(row.cwr);
        doc=OpenPart(row.model,true,out owned);
        try {
            var sm=sim.ActiveDoc.StudyManager; Require(sm.StudyCount==1,"Saved study count mismatch."); sm.ActiveStudy=0;
            var st=sm.GetStudy(0); Require(st.Name==row.study,"Saved study name mismatch.");
            var b=Bodies(doc).Single();
            var fixedRegion=ResolveFaces(doc,b,r.fixed_face); var responseRegion=ResolveFaces(doc,b,r.response_face);
            Require(RegionBox(fixedRegion).Zip(row.fixed_box_m,Close).All(x=>x) &&
                    RegionBox(responseRegion).Zip(row.response_box_m,Close).All(x=>x) &&
                    Close(fixedRegion.Sum(face=>face.GetArea()),row.fixed_area_m2) &&
                    Close(responseRegion.Sum(face=>face.GetArea()),row.response_area_m2),
                    "CAD regions differ after reopening.");
            row.reopened=Read(st,fixedRegion,responseRegion,r);
            CheckReopened(row,directory);
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        row.model_sha256=Hash(row.model);
        Write(Path.Combine(directory,"level.json"),row); return row;
    }
    static double[] InspectPlanarCentroid(IFace2 face, bool planar) {
        if (!planar) return null;
        try { return TrimmedFaceCentroid(face, true); }
        catch (InvalidDataException) { return null; }
        catch (System.Runtime.InteropServices.COMException) { return null; }
    }

    static object InspectFace(IModelDoc2 doc,IFace2 face) {
        var surface = face.IGetSurface();
        bool planar = surface.IsPlane();
        var persist = doc.Extension.GetPersistReference3(face) as byte[];
        return new { face_id = persist==null || persist.Length==0 ? null : Convert.ToBase64String(persist),
            area_m2 = face.GetArea(), box_m = Numbers(face.GetBox()), planar,
            plane_point_m = planar ? Numbers(surface.PlaneParams).Skip(3).Take(3).ToArray() : null,
            normal = planar ? Numbers(face.Normal) : null,
            trimmed_centroid_mm = InspectPlanarCentroid(face, planar) };
    }
    static object InspectEdge(IModelDoc2 doc,IEdge edge) {
        var persist=doc.Extension.GetPersistReference3(edge) as byte[];
        var curve=edge.IGetCurve(); var trim=edge.GetCurveParams3();
        var points=new[]{trim.UMinValue,trim.UMaxValue}.Select(u=>Numbers(curve.Evaluate2(u,0)).Take(3).ToArray()).ToArray();
        return new {edge_id=persist==null || persist.Length==0?null:Convert.ToBase64String(persist),
            free=FreeShellEdge(edge),ends_m=points,length_m=curve.GetLength3(trim.UMinValue,trim.UMaxValue)};
    }

    static void Inspect(string input,string directory) {
        string file=input, configuration=null, studyName=null, approved=null;
        if (string.Equals(Path.GetExtension(input),".json",StringComparison.OrdinalIgnoreCase)) {
            var request=ReadObject(input);
            Keys(request,"model","configuration study model_sha256");
            file=Path.GetFullPath(TextField(request,"model"));
            if (request.ContainsKey("configuration")) configuration=TextField(request,"configuration");
            if (request.ContainsKey("study")) studyName=TextField(request,"study");
            if (request.ContainsKey("model_sha256")) approved=TextField(request,"model_sha256");
        }
        string digest=Hash(file);
        Require(approved==null || SameDigest(approved,digest),"Inspection model differs from the approved fingerprint.");
        bool owned; var doc=OpenPart(file,true,out owned);
        try {
            object definition=null;
            if (studyName!=null) {
                var selected=SelectStudyByIdentity(doc,null,studyName,configuration);
                bool staticStudy=selected.AnalysisType==(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic;
                if (staticStudy && selected.MeshType==(int)swsMeshType_e.swsMeshTypeSolid)
                    definition=new { status="read", fields=SavedDefinition(doc,selected) };
                else if (staticStudy && IsShellArchiveStudy(selected))
                    definition=new { status="read", fields=ReadArchivedShellDefinition(doc,selected) };
                else
                    definition=new { status="requires_specialized_readback", analysis_type=selected.AnalysisType,mesh_type=selected.MeshType };
            } else if (configuration!=null) {
                Require((doc.ConfigurationManager.ActiveConfiguration.Name==configuration || doc.ShowConfiguration2(configuration))
                    && doc.ConfigurationManager.ActiveConfiguration.Name==configuration,
                    "Cannot activate the requested inspection configuration: "+configuration);
            }
            var bodies=Bodies(doc); var sm=sim.ActiveDoc.StudyManager;
            var sheets=((IPartDoc)doc).GetBodies2((int)swBodyType_e.swSheetBody,false) as Array;
            var partSheets = sheets == null ? new IBody2[0] : sheets.Cast<IBody2>().ToArray();
            var result=new {model=Path.GetFullPath(file),sha256=digest,configuration=doc.ConfigurationManager.ActiveConfiguration.Name,
                geometry_identity=PartGeometryIdentity(bodies,partSheets,digest),
                configurations=((Array)doc.GetConfigurationNames()).Cast<string>().ToArray(),
                reference_axes=ReadModelReferenceAxes(doc),
                study_definition=definition,
                studies=Enumerable.Range(0,sm.StudyCount).Select(i=>sm.GetStudy(i).Name).ToArray(),
                study_inventory=Enumerable.Range(0,sm.StudyCount).Select(i=>{
                    var s=sm.GetStudy(i);
                    return new {index=i,name=s.Name,configuration=s.ConfigurationName,analysis_type=s.AnalysisType,mesh_type=s.MeshType};
                }).ToArray(),
                bodies=bodies.Select(b=>new{volume_m3=Numbers(b.GetMassProperties(1))[3],box_m=Numbers(b.GetBodyBox()),
                    extents_m=Enumerable.Range(0,6).Select(i=>ExtremeCoordinate(b,i%3,i<3?-1:1)).ToArray(),
                    faces=Faces(b).Select(f=>InspectFace(doc,f)).ToArray()}).ToArray(),
                sheets=sheets==null?new object[0]:sheets.Cast<IBody2>().Select(b=>(object)new {
                    faces=Faces(b).Select(f=>InspectFace(doc,f)).ToArray(),
                    edges=((Array)b.GetEdges()).Cast<IEdge>().Select(e=>InspectEdge(doc,e)).ToArray()}).ToArray()};
            Require(SameDigest(Hash(file),digest),"The saved part changed during inspection.");
            Write(Path.Combine(directory,"inspection.json"),result); Console.WriteLine(Json.Serialize(result));
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
    }
    static object PartGeometryIdentity(IBody2[] solids, IBody2[] sheets, string digest) {
        if (solids.Length + sheets.Length == 0) return null;
        var area = solids.Concat(sheets).SelectMany(Faces).Sum(face => face.GetArea()) * 1e6;
        var volumes = solids.Select(body => Numbers(body.GetMassProperties(1))[3]).ToArray();
        Require(Finite(area) && area > 0 && volumes.All(volume => Finite(volume) && volume > 0),
            "Invalid CAD geometry identity measures.");
        return new {schema_version=1,cad_sha256=digest,surface_area_mm2=area,solid_volume_mm3=volumes.Sum()*1e9};
    }

    [STAThread] public static int Main(string[] args) {
        Mutex mutex=null; bool locked=false;
        string bendingDirectory=null, bendingStage=null;
        try {
            bool checkListing=args.Length==5 && args[0]=="read-level" && args[4]=="check-solver-listing";
            bool importAsMultibodyPart = args.Length == 5 && args[0] == "import-step" && args[4] == "import-as-multibody-part";
            Require(args.Length==3 || args.Length==4 || checkListing || importAsMultibodyPart,
                    "Expected operation, input file, fresh output directory and optional wait seconds.");
            int waitSeconds=0;
            Require(args.Length==3 || (int.TryParse(args[3],out waitSeconds) && waitSeconds>=0 && waitSeconds<=2147483),
                    "Native wait seconds must fit the Windows wait interval.");
            mutex=new Mutex(false,@"Local\SwStaticNativeAdapter");
            try { locked=mutex.WaitOne(TimeSpan.FromSeconds(waitSeconds)); } catch(AbandonedMutexException) { locked=true; }
            Require(locked,"Another native adapter is using this SOLIDWORKS session. Retry once it finishes.");
            CultureInfo.CurrentCulture=CultureInfo.InvariantCulture;
            var path=Path.GetFullPath(args[1]); var dir=Path.GetFullPath(args[2]);
            Require(!Directory.Exists(dir) && !File.Exists(dir),"Output directory must be new.");
            Directory.CreateDirectory(dir);
            ShellBendingRequest bending=null;
            string bendingHash=null;
            if(args[0]=="shell-bending") {
                bendingDirectory=dir; bendingStage="request";
                string copy=Path.Combine(dir,"request.json"); File.Copy(path,copy);
                bendingHash=Hash(copy);
                bending=ReadShellBendingRequest(ReadPinned(copy,bendingHash));
                Require(SameDigest(Hash(bending.model),bending.model_sha256),"Approved shell model fingerprint differs.");
                bendingStage="native_execution";
            }
            sw=(ISldWorks)Marshal.GetActiveObject("SldWorks.Application");
            if(args[0]=="rebuild-prism") {RebuildPrism(path,dir);return 0;}
            if(args[0]=="shell-ends") {ShellEnds(path,dir);return 0;}
            if (args[0] == "import-step") {
                if (importAsMultibodyPart) ImportStepAsMultibodyPart(path, dir);
                else ImportStep(path, dir);
                return 0;
            }
            var cb=(ICwAddincallback)sw.GetAddInObject("CosmosWorks.CosmosWorks");
            Require(cb!=null,"SOLIDWORKS Simulation add-in unavailable."); sim=cb.CosmosWorks;
            if(args[0]=="inspect") {Inspect(path,dir);return 0;}
            if(args[0]=="read-thermal-shell" || args[0]=="read-thermal") {
                ReadThermalStudy(path,dir,args[0]=="read-thermal-shell");return 0;
            }
            if(args[0]=="read-assembly-thermal-contact") {
                ReadAssemblyThermalContact(path,dir);return 0;
            }
            if(args[0]=="read-drop-study" || args[0]=="rerun-drop") {
                DropTestStudy(path,dir,args[0]=="rerun-drop");return 0;
            }
            if(bending!=null) return RunShellBending(bending,bendingHash,dir);
            if(args[0]=="shell-gravity") {ShellGravity(path,dir);return 0;}
            if(args[0]=="read-level") return ReadLevel(path,dir,checkListing);
            if(args[0]=="verify-nonlinear-block") { VerifyNonlinearBlock(path,dir); return 0; }
            if(args[0]=="rerun") {RerunSavedStudy(path,dir);return 0;}
            if(args[0]=="rerun-shell") {RerunShellArchive(path,dir);return 0;}
            if(args[0]=="probe-advanced") {ProbeAdvancedStudy(path,dir);return 0;}
            if(args[0]=="inventory-advanced") {InspectAdvancedModes(path,dir);return 0;}
            if(args[0]=="export-modal-mesh") {ExportAdvancedModeMesh(path,dir);return 0;}
            if(args[0]=="export-shell-buckling-mesh") {ExportShellBucklingMesh(path,dir);return 0;}
            if(args[0]=="reopen-shell-buckling-mesh") {ReopenShellBucklingMesh(path,dir);return 0;}
            if(args[0]=="read-plate-boundaries") {ReadPlateBoundaries(path,dir);return 0;}
            bool modalAssemblyAction=false;
            RunModalAssemblyAction(args[0],path,dir,ref modalAssemblyAction);
            if(modalAssemblyAction) return 0;
            RunAssemblyStaticAction(args[0],path,dir,ref modalAssemblyAction);
            if(modalAssemblyAction) return 0;
            bool solidFaceAction=false;
            RunSolidFaceAction(args[0],path,dir,ref solidFaceAction);
            if(solidFaceAction) return 0;
            if(args[0]=="export-solid-mesh") {ExportSavedSolidMesh(path,dir);return 0;}
            Require(args[0]=="solve","Unknown operation.");
            string frozen=Path.Combine(dir,"request.json"); File.Copy(path,frozen);
            var r=ReadRequest(ReadObject(frozen));
            string modelHash=Hash(r.model), requestHash=Hash(frozen);
            Require(r.model_sha256==null || SameDigest(modelHash,r.model_sha256),"Solve model differs from the approved CAD.");
            string provenanceHash=FreezeProvenance(path,dir,requestHash,r.model,modelHash);
            var levels=new List<Level>();
            GateResult gates=null;
            foreach(var size in r.mesh_mm) {
                levels.Add(SolveLevel(r,Path.Combine(dir,"level-"+(levels.Count+1)),size,modelHash,requestHash));
                gates=Replay(r,levels);
                if(gates.valid) break;
            }
            Require(Hash(r.model)==modelHash,"Source model changed during run.");
            var summary=new{schema_version=2,provenance_sha256=provenanceHash,input_sha256=modelHash,request_sha256=requestHash,configuration=r.configuration ?? "sole configuration",component=r.component,direction=r.direction,extreme=r.extreme,unit="mm",
                mesh_relative_change=gates.mesh_relative_change,mesh_relative_tolerance=r.mesh_rel_tol,balance_relative_tolerance=r.balance_rel_tol,valid=gates.valid,stop_reason=gates.stop_reason,
                engineering_requirement="not_specified",levels=levels.ToArray()};
            Write(Path.Combine(dir,"summary.json"),summary); Console.WriteLine(Json.Serialize(summary)); return gates.valid?0:3;
        } catch(Exception e) {
            Console.Error.WriteLine(e.ToString());
            if(bendingDirectory!=null) Write(Path.Combine(bendingDirectory,"failure.json"),new {stage=bendingStage,error=e.Message});
            return 2;
        }
        finally { if(locked) mutex.ReleaseMutex(); if(mutex!=null) mutex.Dispose(); }
    }
}
