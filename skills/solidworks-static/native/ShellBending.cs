using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    sealed class BendingRegionBinding {
        public ShellEdgeRegion rule;
        public IEdge[] edges;
        public object geometry;

        public Dictionary<int,double[]> Nodes(ICWMesh mesh, double[] coordinates, IBody2 body, out string method) {
            if (rule.edge_ids!=null) {
                method="native associations of approved CAD edges";
                return ShellEdgeNodes(mesh,coordinates,edges);
            }
            int axis=Axis(rule.axis);
            bool planar=PrismaticAxis(body,axis) && IsPlanarFreeEnd(body,axis,rule.coordinate_mm,rule.band_mm);
            return ShellEndNodes(mesh,coordinates,edges,axis,rule.coordinate_mm,rule.band_mm,planar,out method);
        }
    }
    sealed class BendingBindings {
        public BendingRegionBinding[] supports;
        public BendingRegionBinding load, probe;
    }

    static BendingRegionBinding BindBendingRegion(IModelDoc2 doc,IBody2 body, ShellEdgeRegion rule, string role) {
        var edges=rule.edge_ids==null?EndEdges(body,Axis(rule.axis),rule.coordinate_mm,rule.band_mm):
            ResolveFreeEdges(doc,body,rule.edge_ids);
        var geometry=edges.Select(edge=>{
            var curve=edge.IGetCurve();
            var trim=edge.GetCurveParams3();
            var start=Numbers(curve.Evaluate2(trim.UMinValue,0)).Take(3).ToArray();
            var end=Numbers(curve.Evaluate2(trim.UMaxValue,0)).Take(3).ToArray();
            var lengthM=curve.GetLength3(trim.UMinValue,trim.UMaxValue);
            var chord=Norm(end.Zip(start,(a,b)=>a-b).ToArray());
            return new {
                length_mm=1000*lengthM,start_m=start,end_m=end,
                mid_parameter_m=Numbers(curve.Evaluate2((trim.UMinValue+trim.UMaxValue)/2,0)).Take(3).ToArray(),
                straight=chord>0 && Math.Abs(lengthM-chord)<=1e-9
            };
        }).OrderBy(edge=>edge.mid_parameter_m[0]).ThenBy(edge=>edge.mid_parameter_m[1]).ThenBy(edge=>edge.mid_parameter_m[2]).ToArray();
        double length=geometry.Sum(edge=>edge.length_mm);
        Require(edges.Length==rule.expected_edge_count && Finite(length) &&
                Math.Abs(length-rule.expected_length_mm)<=rule.length_tol_mm,
                role+" edge binding differs: "+edges.Length+" edge(s), "+length+" mm total.");
        // A STEP line may arrive as a spline parameterization. Verify its path by arc length and chord.
        if(role=="load") Require(geometry.Single().straight,"The load region must be a straight free edge.");
        var region=new Dictionary<string,object>{{"kind",rule.kind},{"edge_count",edges.Length},{"length_mm",length},{"edges",geometry}};
        if (rule.edge_ids==null) {
            region.Add("axis",rule.axis);
            region.Add("coordinate_mm",rule.coordinate_mm);
            region.Add("band_mm",rule.band_mm);
        } else region.Add("edge_ids",rule.edge_ids);
        return new BendingRegionBinding {rule=rule,edges=edges,geometry=region};
    }

    static BendingBindings ResolveBendingBindings(IModelDoc2 doc,IBody2 body, ShellBendingRequest request) {
        var supports=request.restraints.Select((support,index)=>BindBendingRegion(doc,body,support.region,"restraint "+(index+1))).ToArray();
        var load=BindBendingRegion(doc,body,request.load.region,"load");
        var selected=new List<IEdge>();
        foreach(var edge in supports.SelectMany(region=>region.edges).Concat(load.edges)) {
            Require(!selected.Any(other=>sw.IsSame(edge,other)==1),"The same edge is bound to multiple restraint/load entries.");
            selected.Add(edge);
        }
        return new BendingBindings {supports=supports,load=load,probe=BindBendingRegion(doc,body,request.metric.region,"metric")};
    }

    static int BendingRestraintType(string kind) {
        return kind=="fixed" ? (int)swsRestraintType_e.swsRestraintTypeFixed : (int)swsRestraintType_e.swsRestraintTypeImmovable;
    }

    static void ApplyBendingConditions(ICWStudy study, IFeature basis, ShellBendingRequest request, BendingBindings bindings) {
        var manager=study.LoadsAndRestraintsManager;
        int error;
        for(int i=0;i<bindings.supports.Length;i++) {
            manager.AddRestraint(BendingRestraintType(request.restraints[i].kind),
                bindings.supports[i].edges.Cast<object>().ToArray(),null,out error);
            Check(error,"Create shell restraint "+(i+1));
        }
        var force=request.load.force_N;
        int componentMask=(force[0]!=0?1:0)+(force[1]!=0?2:0)+(force[2]!=0?4:0);
        var components=force.Concat(new double[3]).ToArray();
        // One line edge, SI units, selected direction in the exact global XY plane basis.
        manager.AddForce3((int)swsForceType_e.swsForceTypeForceOrMoment,
            (int)swsSelectionType_e.swsSelectionFaceEdgeVertexPoint,2,0,0,0,new double[0],new double[0],
            false,false,0,0,componentMask,0,components,false,false,bindings.load.edges.Cast<object>().ToArray(),
            basis,false,out error);
        Check(error,"Apply total force to the shell edge");
    }

    static bool SameBendingEdges(ICWLoadsAndRestraints item, IEdge[] expected, IFeature referencePlane=null) {
        var matched=new HashSet<int>();
        bool sawReference=false;
        for(int i=0;i<item.EntityCount;i++) {
            int selection;
            object entity=item.GetEntityAt(i,out selection);
            // Selected-direction force may report its last reference slot as null (type 0).
            // The caller separately verifies the reference plane via GetReferenceGeometry.
            if(referencePlane!=null && !sawReference &&
               (entity==null ? selection==0 && i==item.EntityCount-1 : sw.IsSame(referencePlane,entity)==1)) {
                sawReference=true;
                continue;
            }
            if(entity==null) return false;
            int index=Array.FindIndex(expected,e=>sw.IsSame(e,entity)==1);
            if(index<0 || !matched.Add(index)) return false;
        }
        return matched.Count==expected.Length;
    }

    static object ReadBendingDefinition(ICWStudy study, IFeature basis, IBody2 body, ShellBendingRequest request,
                                        BendingBindings bindings, string resultDirectory) {
        var options=study.StaticStudyOptions;
        int meshType=study.MeshType;
        Require(study.Name==ShellBendingStudy && study.ConfigurationName==request.configuration &&
                study.AnalysisType==0 && !options.LargeDisplacement2 && !options.UseInertialRelief2 && !options.UseSoftSpring2,
                "Shell study, configuration or linear static options differ.");
        Require(string.Equals(Path.GetFullPath(options.ResultFolder).TrimEnd('\\'),resultDirectory.TrimEnd('\\'),
                    StringComparison.OrdinalIgnoreCase),"Shell result folder differs.");
        Require(meshType==(int)swsMeshType_e.swsMeshTypeSurfaces || meshType==(int)swsMeshType_e.swsMeshTypeMidSurface ||
                meshType==(int)swsMeshType_e.swsMeshTypeMixed,"Study did not select a shell-capable mesh.");
        var faces=Faces(body);
        var shells=study.ShellManager;
        var area=faces.Sum(face=>face.GetArea());
        Require(shells.ShellCount>0 && Finite(area) && area>0,"Invalid shell definitions or shell area.");
        for(int i=0;i<shells.ShellCount;i++) {
            int error;
            var shell=shells.GetShellAt(i,out error);
            Check(error,"Get shell definition");
            CheckShellDefinition(shell,request.thickness_mm,request.material);
        }
        var manager=study.LoadsAndRestraintsManager;
        Require(manager.Count==bindings.supports.Length+1,"Unexpected number of loads and restraints.");
        var entries=Enumerable.Range(0,manager.Count).Select(i=>{
            int error;
            var entry=(ICWLoadsAndRestraints)manager.GetLoadsAndRestraints(i,out error);
            Check(error,"Read shell boundary item");
            return entry;
        }).ToArray();
        var fixtures=bindings.supports.Select((bound,i)=>{
            var support=request.restraints[i];
            var candidates=entries.Where(entry=>entry.Type==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint
                && ((ICWRestraint)entry).RestraintType==BendingRestraintType(support.kind)
                && SameBendingEdges(entry,bound.edges)).ToArray();
            Require(candidates.Length==1,"Saved shell restraint "+(i+1)+" does not match its edges and degrees of freedom.");
            var fixture=candidates.Single();
            bool fixedAll=support.kind=="fixed";
            return new {name=fixture.Name,kind=support.kind,native_type=((ICWRestraint)fixture).RestraintType,
                frame="model_global",constrained_dofs=fixedAll?ShellTranslationDofs.Concat(ShellRotationDofs).ToArray():ShellTranslationDofs,
                free_dofs=fixedAll?new string[0]:ShellRotationDofs,region=bound.geometry};
        }).ToArray();
        var forceEntry=entries.Single(entry=>entry.Type==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce);
        var force=(ICWForce)forceEntry;
        int selection;
        var reference=forceEntry.GetReferenceGeometry(out selection);
        bool fx,fy,fz,mx,my,mz;
        double x,y,z,ignoreX,ignoreY,ignoreZ;
        force.GetForceComponentValues2(out fx,out fy,out fz,out x,out y,out z);
        force.GetMomentComponentValues2(out mx,out my,out mz,out ignoreX,out ignoreY,out ignoreZ);
        var vector=new[]{fx?x:0,fy?y:0,fz?z:0};
        bool edgesMatch=SameBendingEdges(forceEntry,bindings.load.edges,basis);
        bool planeMatches=reference!=null && sw.IsSame(basis,reference)==1;
        var selections=edgesMatch?null:Enumerable.Range(0,forceEntry.EntityCount).Select(i=>{
            int code;
            var entity=forceEntry.GetEntityAt(i,out code);
            return new {code,missing=entity==null,edge=entity is IEdge,face=entity is IFace2,feature=entity is IFeature,plane=entity is IRefPlane,
                identity=entity==null ? -1 : sw.IsSame(bindings.load.edges[0],entity),
                reference_identity=entity==null ? -1 : sw.IsSame(basis,entity)};
        }).ToArray();
        Require(force.ForceType==(int)swsForceType_e.swsForceTypeForceOrMoment &&
                force.Unit==(int)swsForceUnit_e.swsForceUnitNOrNm && !force.IncludeNonUniformDistribution2 &&
                !mx && !my && !mz && edgesMatch && planeMatches &&
                new[]{fx,fy,fz}.Zip(request.load.force_N,(enabled,value)=>enabled==(value!=0)).All(v=>v) &&
                vector.Zip(request.load.force_N,Close).All(v=>v),"Saved shell force differs: "+Json.Serialize(new {
                    type=force.ForceType,unit=force.Unit,nonuniform=force.IncludeNonUniformDistribution2,
                    enabled=new[]{fx,fy,fz},components=new[]{x,y,z},moment_enabled=new[]{mx,my,mz},edgesMatch,planeMatches,
                    reference_selection=selection,entity_count=forceEntry.EntityCount,selections
                }));
        return new {
            study=study.Name,configuration=study.ConfigurationName,analysis_type=request.analysis_type,
            native_analysis_type=study.AnalysisType,mesh_type=meshType,shell_definitions=shells.ShellCount,
            face_count=faces.Length,surface_area_m2=area,offset="middle",formulation="thin",
            midsurface_source=request.midsurface_source,thickness_mm=request.thickness_mm,thickness_source=request.thickness_source,
            material=request.material,connections=request.connections,load_step=request.load_step,result_step=request.result_step,
            large_displacement=options.LargeDisplacement2,inertial_relief=options.UseInertialRelief2,soft_spring=options.UseSoftSpring2,
            restraints=fixtures,load=new {name=forceEntry.Name,kind=request.load.kind,native_type=force.ForceType,
                frame=request.load.frame,distribution=request.load.distribution,force_N=vector,reference_plane=basis.Name,
                region=bindings.load.geometry},
            metric=BendingMetricRecord(request),probe_region=bindings.probe.geometry,
            stress=new {quantity="von_mises",unit="MPa",sampling="nodal",averaging="native_nodal_unspecified",
                region="all_shell_faces",surfaces=new[]{"top","bottom"}}
        };
    }

    static double[] BendingCross(double[] p, double[] f) {
        return new[]{p[1]*f[2]-p[2]*f[1],p[2]*f[0]-p[0]*f[2],p[0]*f[1]-p[1]*f[0]};
    }

    static ShellBendingFields ReadBendingFields(ICWStudy study, IBody2 body, ShellBendingRequest request, BendingBindings binding) {
        var mesh=study.Mesh;
        var coordinates=ShellMeshNodes(mesh);
        string method;
        var probe=binding.probe.Nodes(mesh,coordinates,body,out method);
        var supports=new Dictionary<int,double[]>();
        foreach(var region in binding.supports) {
            string supportMethod;
            foreach(var node in region.Nodes(mesh,coordinates,body,out supportMethod)) supports[node.Key]=node.Value;
        }
        var result=new ShellBendingFields {node_method=method,region_nodes=probe.Count,support_nodes=supports.Count,
            reaction_N=new double[3],reaction_moment_about_origin_Nm=new double[3]};
        var direction=BendingMetricDirection(request.metric);
        int error,probeCount=0,supportCount=0,peakNode=0;
        double maxMotion=-1;
        var displacements=Numbers(study.Results.GetTranslationalDisplacement(request.result_step,null,0,out error));
        Check(error,"Read global shell translations in mm");
        Require(displacements.Length==5*mesh.NodeCount,"Unexpected shell translation table length.");
        var seen=new HashSet<int>();
        for(int i=0;i<displacements.Length;i+=5) {
            int node=(int)displacements[i];
            var u=new[]{displacements[i+1],displacements[i+2],displacements[i+3]};
            double motion=Norm(u);
            Require(node>0 && seen.Add(node) && Finite(motion),"Invalid or duplicate shell translations.");
            if(motion>maxMotion) {maxMotion=motion;peakNode=node;}
            if(supports.ContainsKey(node)) {
                result.max_support_translation_mm=Math.Max(result.max_support_translation_mm,motion);
                supportCount++;
            }
            double[] point;
            if(!probe.TryGetValue(node,out point)) continue;
            double component=u.Zip(direction,(v,d)=>v*d).Sum();
            if(probeCount==0 || (request.metric.aggregation=="min" ? component<result.value_mm : component>result.value_mm)) {
                result.node=node; result.xyz_m=point; result.value_mm=component; result.u_mm=u;
            }
            probeCount++;
        }
        Require(probeCount==probe.Count && supportCount==supports.Count &&
                result.max_support_translation_mm<=1e-7+1e-6*maxMotion,"Missing shell region nodes or nonzero prescribed translations.");
        double px,py,pz;
        Check(mesh.GetNodeLocation(peakNode,out px,out py,out pz),"Locate global shell URES peak");
        result.global_ures_mm=new SavedMaximum {node=peakNode,value=maxMotion,xyz_m=new[]{px,py,pz}};

        var reactions=Numbers(study.Results.GetReactionForcesAndMoments(request.result_step,null,0,out error));
        Check(error,"Read shell reactions in N and Nm");
        Require(reactions.Length%9==0,"Unexpected shell reaction table length.");
        seen.Clear();
        for(int i=0;i<reactions.Length;i+=9) {
            int node=(int)reactions[i];
            double[] position;
            if(!supports.TryGetValue(node,out position)) continue;
            Require(seen.Add(node),"Duplicate shell reaction node.");
            var nodalForce=new[]{reactions[i+1],reactions[i+2],reactions[i+3]};
            var armMoment=BendingCross(position,nodalForce);
            for(int j=0;j<3;j++) {
                result.reaction_N[j]+=nodalForce[j];
                result.reaction_moment_about_origin_Nm[j]+=armMoment[j]+reactions[i+5+j];
            }
        }
        Require(seen.Count==supports.Count && result.reaction_N.All(Finite) && result.reaction_moment_about_origin_Nm.All(Finite),
                "Incomplete shell support reactions.");
        var faces=Faces(body);
        result.top_von_MPa=ShellPeak(study,faces,(int)swsShellFace_e.swsShellFace_Top,out result.top_stress_error);
        result.bottom_von_MPa=ShellPeak(study,faces,(int)swsShellFace_e.swsShellFace_Bottom,out result.bottom_stress_error);
        return result;
    }

    static ShellBendingFields ReopenBendingLevel(ShellBendingLevel level, ShellBendingRequest request, string directory) {
        bool owned;
        var doc=OpenPart(level.model,true,out owned);
        try {
            ActivateShellConfiguration(doc,request.configuration);
            var manager=sim.ActiveDoc.StudyManager;
            Require(owned && manager.StudyCount==1,"Expected one saved shell bending study in an unopened part.");
            manager.ActiveStudy=0;
            var study=manager.GetStudy(0);
            Require(study.Mesh.NodeCount==level.nodes && study.Mesh.ElementCount==level.elements && study.Mesh.Quality==level.mesh_quality,
                    "Reopened shell mesh differs.");
            string activeCwr=BoundStudyCwr(study.StaticStudyOptions.ResultFolder,level.model,study.Name,level.cwr);
            VerifyStudyCwr(activeCwr,level.cwr,level.cwr_sha256);
            var body=OneSheet(doc);
            var bindings=ResolveBendingBindings(doc,body,request);
            var definition=ReadBendingDefinition(study,GlobalXY(doc),body,request,bindings,directory);
            var previous=ReadPinned(Path.Combine(directory,"definition.json"),level.definition_sha256);
            Require(SameJson(Json.DeserializeObject(Json.Serialize(definition)),previous),"Shell definition or geometry differs on reopen.");
            var fields=ReadBendingFields(study,body,request,bindings);
            VerifyStudyCwr(activeCwr,level.cwr,level.cwr_sha256);
            return fields;
        } finally {if(owned) sw.CloseDoc(doc.GetTitle());}
    }

    static ShellBendingLevel SolveBendingLevel(ShellBendingRequest request, string requestHash, string directory, double size) {
        Directory.CreateDirectory(directory);
        var level=new ShellBendingLevel {element_size_mm=size,input_sha256=request.model_sha256.ToLowerInvariant(),request_sha256=requestHash,
            model=Path.Combine(directory,"shell_"+Guid.NewGuid().ToString("N").Substring(0,12)+".sldprt"),applied_force_N=request.load.force_N};
        File.Copy(request.model,level.model);
        File.SetAttributes(level.model,FileAttributes.Normal);
        Require(SameDigest(Hash(level.model),request.model_sha256),"Approved model changed during copying.");
        bool owned;
        string meshOnly=null;
        var doc=OpenPart(level.model,false,out owned);
        try {
            ActivateShellConfiguration(doc,request.configuration);
            var manager=sim.ActiveDoc.StudyManager;
            Require(owned && manager.StudyCount==0,"Shell creation requires an unopened copy without an existing study.");
            var body=OneSheet(doc);
            var bindings=ResolveBendingBindings(doc,body,request);
            var basis=GlobalXY(doc);
            int error,warnings=0;
            var study=manager.CreateNewStudy3(ShellBendingStudy,0,0,out error);
            Check(error,"Create shell bending study");
            var options=study.StaticStudyOptions;
            options.LargeDisplacement2=false; options.UseInertialRelief2=false; options.UseSoftSpring2=false; options.ResultFolder=directory;
            ConfigureShells(study,Faces(body),request.thickness_mm,request.material);
            ApplyBendingConditions(study,basis,request,bindings);
            var definition=Path.Combine(directory,"definition.json");
            Write(definition,ReadBendingDefinition(study,basis,body,request,bindings,directory));
            level.definition_sha256=Hash(definition);
            var mesh=study.Mesh;
            mesh.MesherType=0; mesh.Quality=1;
            Check(study.CreateMesh(0,size,size*0.05),"Mesh bending shell");
            level.elements=mesh.ElementCount; level.nodes=mesh.NodeCount; level.mesh_quality=mesh.Quality;
            Require(level.elements>0 && level.nodes>0 && level.mesh_quality==1 && !mesh.IsMeshFailed2,"Invalid shell mesh.");
            var before=Directory.GetFiles(directory,"*.cwr");
            if(before.Length==1) meshOnly=Hash(before[0]);
            Write(Path.Combine(directory,"mesh.json"),new {element_size_mm=size,level.mesh_quality,level.nodes,level.elements,mesh_only_cwr_sha256=meshOnly});
            Console.Error.WriteLine("Solving shell bending at "+size+" mm with "+level.elements+" elements.");
            level.solver_code=study.RunAnalysis();
            ArchiveSolverLogs(directory);
            Check(level.solver_code,"Solve shell bending");
            level.live=ReadBendingFields(study,body,request,bindings);
            Write(Path.Combine(directory,"live.json"),level.live);
            error=0;
            Require(doc.Save3(1,ref error,ref warnings) && error==0,"Saving shell bending study failed: "+error);
        } finally {if(owned) sw.CloseDoc(doc.GetTitle());}
        var databases=Directory.GetFiles(directory,"*.cwr");
        Require(databases.Length==1 && new FileInfo(databases[0]).Length>0,"Expected one new shell bending CWR.");
        level.cwr=databases[0]; level.cwr_sha256=Hash(level.cwr); level.model_sha256=Hash(level.model);
        Require(meshOnly==null || !SameDigest(meshOnly,level.cwr_sha256),"CWR did not change after meshing.");
        level.reopened=ReopenBendingLevel(level,request,directory);
        Require(SameBendingReading(level.live,level.reopened),
                "Reopened shell field or reactions differ from the live solve.");
        Require(SameDigest(Hash(level.cwr),level.cwr_sha256) && SameDigest(Hash(level.model),level.model_sha256),
                "The shell model or CWR changed during reopen.");
        level.force_residual_ratio=ForceRatio(level.reopened.reaction_N,level.applied_force_N);
        Write(Path.Combine(directory,"level.json"),level);
        return level;
    }

    static int RunShellBending(ShellBendingRequest request, string requestHash, string directory) {
        var levels=new List<ShellBendingLevel>();
        ShellBendingGates gates=null;
        foreach(double size in request.mesh_mm) {
            levels.Add(SolveBendingLevel(request,requestHash,Path.Combine(directory,"level-"+(levels.Count+1)),size));
            gates=ReplayShellBending(request,levels);
            if(gates.valid) break;
        }
        Require(SameDigest(Hash(request.model),request.model_sha256) && SameDigest(Hash(Path.Combine(directory,"request.json")),requestHash),
                "Approved model or frozen request changed during solve.");
        var summary=new {kind=ShellBendingKind,schema_version=1,request_sha256=requestHash,input_sha256=request.model_sha256.ToLowerInvariant(),
            sw_version=sw.RevisionNumber(),simulation_version=sim.VersionNumber,
            engineering_requirement="not_specified",level_count=levels.Count,gates=gates};
        Write(Path.Combine(directory,"summary.json"),summary);
        Console.WriteLine(Json.Serialize(summary));
        return gates.valid?0:3;
    }

    static int ReadBendingArchive(string path, string output, Dictionary<string,object> record, string recordHash, bool checkListing) {
        var level=Json.ConvertToType<ShellBendingLevel>(record);
        string directory=Path.GetDirectoryName(path);
        string requestPath=Path.Combine(Path.GetDirectoryName(directory),"request.json");
        var request=ReadShellBendingRequest(ReadPinned(requestPath,level.request_sha256));
        Require(level.solver_code==0 && level.nodes>0 && level.elements>0 && level.mesh_quality==1,
                "Select a completed shell bending level.");
        level.model=Path.Combine(directory,Path.GetFileName(level.model));
        level.cwr=Path.Combine(directory,Path.GetFileName(level.cwr));
        Require(SameDigest(Hash(level.model),level.model_sha256) && SameDigest(Hash(level.cwr),level.cwr_sha256) &&
                sw.GetOpenDocumentByName(level.model)==null,"Archived model/CWR differs or the work copy is already open.");
        string previousTitle=sw.IActiveDoc2==null ? null : sw.IActiveDoc2.GetTitle();
        try {
            var fields=ReopenBendingLevel(level,request,directory);
            Require(SameBendingReading(fields,level.reopened),
                    "The independently reopened shell result differs.");
            Require(SameDigest(Hash(level.model),level.model_sha256) && SameDigest(Hash(level.cwr),level.cwr_sha256) &&
                    SameDigest(Hash(path),recordHash) && SameDigest(Hash(requestPath),level.request_sha256),
                    "The archived shell evidence changed during readback.");
            var result=new {kind=ShellBendingLevelKind,schema_version=1,level_sha256=recordHash,level.model_sha256,level.cwr_sha256,
                level.definition_sha256,level.request_sha256,study=ShellBendingStudy,request.configuration,request.result_step,
                level.nodes,level.elements,coordinates="global m",displacement="global mm",metric=BendingMetricRecord(request),fields=fields};
            Write(Path.Combine(output,"fields.json"),result);
            return checkListing ? WriteLevelListing(output,level.cwr,recordHash,level.model_sha256,level.cwr_sha256,
                ShellBendingStudy,request.configuration,level.nodes,level.elements,fields.global_ures_mm,null) : 0;
        } finally {
            if(previousTitle!=null) {int error=0; sw.ActivateDoc3(previousTitle,false,0,ref error);}
        }
    }
}
