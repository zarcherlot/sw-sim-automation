using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    public sealed class ShellRequest {
        public string model, model_sha256, configuration, axis, thickness_source;
        public string[] fixed_edge_ids, free_edge_ids;
        public double fixed_mm, free_mm, end_band_mm, thickness_mm, mesh_mm;
        public double[] gravity_m_s2;
        public MaterialInput material;
    }

    static ShellRequest ShellInput(string path) {
        var data = ReadObject(path);
        const string common="model model_sha256 thickness_source thickness_mm mesh_mm gravity_m_s2 material";
        bool explicitEdges=data.ContainsKey("fixed_edge_ids") || data.ContainsKey("free_edge_ids");
        Keys(data,common+(explicitEdges?" fixed_edge_ids free_edge_ids":" axis fixed_mm free_mm end_band_mm"),"configuration");
        if (data.ContainsKey("configuration")) TextField(data,"configuration");
        if (explicitEdges)
            Require(!CadIds(data["fixed_edge_ids"],"fixed_edge_ids").Intersect(
                    CadIds(data["free_edge_ids"],"free_edge_ids"),StringComparer.Ordinal).Any(),
                    "Clamp and probe must use distinct CAD edges.");
        else foreach (var k in new[]{"fixed_mm","free_mm","end_band_mm"}) Number(data[k],k);
        var material=ObjectAt(data["material"],"material");
        Keys(material,"name young_pa poisson density_kg_m3");
        TextField(material,"name");
        foreach (var k in new[]{"young_pa","poisson","density_kg_m3"}) Number(material[k],k);
        NumberArray(data["gravity_m_s2"],"gravity_m_s2",3);
        foreach (var k in new[]{"thickness_mm","mesh_mm"}) Number(data[k],k);
        TextField(data,"thickness_source");
        var r = Json.ConvertToType<ShellRequest>(data);
        Require(r.thickness_mm>0 && r.mesh_mm>0,"Invalid shell thickness or mesh size.");
        Require(r.material.young_pa>0 && r.material.density_kg_m3>0 && r.material.poisson>-1 && r.material.poisson<0.5 && !string.IsNullOrWhiteSpace(r.material.name),"Invalid isotropic material.");
        double acceleration=Norm(r.gravity_m_s2);
        Require(Finite(acceleration) && acceleration>0,"Specify a finite nonzero gravity vector.");
        if (!explicitEdges) {
            int a=Axis(r.axis);
            Require(r.end_band_mm>0 && Math.Abs(r.free_mm-r.fixed_mm)>2*r.end_band_mm,"Invalid or intersecting end bands.");
            Require(Math.Abs(r.gravity_m_s2[a])<=1e-8*acceleration,"The end-band profile requires transverse gravity.");
        }
        Require(Path.IsPathRooted(r.model) && string.Equals(Path.GetExtension(r.model),".sldprt",StringComparison.OrdinalIgnoreCase) &&
                SameDigest(r.model_sha256,Hash(r.model)),"Shell source part differs from its approved fingerprint.");
        return r;
    }

    static IBody2 OneSheet(IModelDoc2 doc) {
        var sheets = ((IPartDoc)doc).GetBodies2(1,false) as Array;
        Require(sheets!=null && sheets.Length==1 && Bodies(doc).Length==0,"Expected a single sheet body with no solid bodies.");
        return (IBody2)sheets.GetValue(0);
    }

    static string ActivateShellConfiguration(IModelDoc2 doc, string configuration) {
        if(configuration==null)
            Require(((Array)doc.GetConfigurationNames()).Length==1,"Specify which shell configuration to solve.");
        else
            Require(doc.ConfigurationManager.ActiveConfiguration.Name==configuration || doc.ShowConfiguration2(configuration),
                    "Cannot activate the requested shell configuration.");
        return doc.ConfigurationManager.ActiveConfiguration.Name;
    }

    static bool FreeShellEdge(IEdge edge) {
        var neighbours=edge.GetTwoAdjacentFaces2() as Array;
        return neighbours!=null && neighbours.Cast<object>().Count(x=>x!=null)==1;
    }

    static IEdge[] ResolveFreeEdges(IModelDoc2 doc, IBody2 body, string[] ids) {
        var candidates=((Array)body.GetEdges()).Cast<IEdge>().Where(FreeShellEdge).ToArray();
        var region=new List<IEdge>();
        foreach (var id in ids) {
            int status;
            var edge=doc.Extension.GetObjectByPersistReference3(DecodeCadId(id),out status) as IEdge;
            Require(status==0 && edge!=null && candidates.Any(e=>sw.IsSame(e,edge)==1),
                    "A CAD edge ID does not resolve to a free boundary of the selected sheet.");
            Require(!region.Any(e=>sw.IsSame(e,edge)==1),"CAD edge IDs resolve to the same edge.");
            region.Add(edge);
        }
        return region.ToArray();
    }

    static IEdge[] EndEdges(IBody2 sheet, int axis, double coordinate, double band) {
        var result = new List<IEdge>();
        foreach (IEdge edge in (Array)sheet.GetEdges()) {
            if (!FreeShellEdge(edge)) continue;
            var param = edge.GetCurveParams3();
            var curve = edge.IGetCurve();
            if (Enumerable.Range(0,5).All(i => {
                double u = param.UMinValue + (param.UMaxValue-param.UMinValue)*i/4.0;
                return Math.Abs(1000*Numbers(curve.Evaluate2(u,0))[axis]-coordinate)<=band;
            })) result.Add(edge);
        }
        Require(result.Count>0,"No free shell edges in the specified end plane band at "+coordinate+" mm.");
        return result.ToArray();
    }

    static int ConfigureShells(ICWStudy study, IFace2[] faces, double thicknessMm, MaterialInput input) {
        var manager = study.ShellManager;
        if (manager.ShellCount==0) Check(manager.CreateShell(faces.Cast<object>().ToArray()),"Define shell faces");
        int count=manager.ShellCount;
        Require(count>0,"No shell definitions created.");
        for (int i=0;i<count;i++) {
            int error;
            var shell=manager.GetShellAt(i,out error); Check(error,"Get shell");
            shell.ShellBeginEdit();
            shell.ShellUnit=(int)swsLinearUnit_e.swsLinearUnitMillimeters;
            shell.ShellThickness=thicknessMm;
            shell.Formulation=(int)swsShellFormulation_e.swsShellFormulationThin;
            shell.ShellOffsetOption=(int)swsShellOffsetOption_e.swsShellOffsetOption_Middle;
            Check(shell.ShellEndEdit(),"Set shell thickness and offset");
            var material=shell.GetDefaultMaterial();
            material.MaterialUnits=0; material.ModelType=0; material.MaterialName=input.name;
            material.SetPropertyByName2("EX",input.young_pa,false);
            material.SetPropertyByName2("NUXY",input.poisson,false);
            material.SetPropertyByName2("DENS",input.density_kg_m3,false);
            Check(shell.SetShellMaterial(material),"Set shell material");
            CheckShellDefinition(shell,thicknessMm,input);
        }
        return count;
    }

    static void CheckShellDefinition(ICWShell shell, double thicknessMm, MaterialInput input) {
        Require(shell.ShellUnit==0 && Close(shell.ShellThickness,thicknessMm) && shell.ShellOffsetOption==0
                && shell.Formulation==0,"Shell thickness, formulation or offset differs.");
        var material=shell.GetShellMaterial();
        bool curve;
        Require(material.ModelType==0 && Close(material.GetPropertyByName2(0,"EX",out curve),input.young_pa)
                && Close(material.GetPropertyByName2(0,"DENS",out curve),input.density_kg_m3)
                && Close(material.GetPropertyByName2(0,"NUXY",out curve),input.poisson),"Shell material readback differs.");
    }

    static void ShellBoundary(ICWStudy study,IModelDoc2 doc,IEdge[] clamp,double[] acc) {
        int error;
        var lm=study.LoadsAndRestraintsManager;
        var fixture=lm.AddRestraint(0,clamp.Cast<object>().ToArray(),null,out error);
        Check(error,"Fix end edges");
        var item=(ICWLoadsAndRestraints)fixture;
        Require(fixture.RestraintType==0 && item.EntityCount==clamp.Length,"Fixed edge count differs.");
        var matched=new HashSet<int>();
        for(int i=0;i<item.EntityCount;i++) {
            int status;
            var bound=item.GetEntityAt(i,out status);
            int index=Array.FindIndex(clamp,e=>sw.IsSame(e,bound)==1);
            Require(index>=0 && matched.Add(index),"Fixed edge readback differs.");
        }
        SetUniformGravity(study,doc,acc);
    }

    static double[] ShellMeshNodes(ICWMesh mesh) {
        var coordinates=Numbers(mesh.GetNodes());
        Require(mesh.NodeCount>0 && coordinates.Length==4*mesh.NodeCount,"Unexpected mesh node table layout.");
        foreach(int index in new[]{0,coordinates.Length-4}) {
            double x,y,z;
            Check(mesh.GetNodeLocation((int)coordinates[index],out x,out y,out z),"Validate node coordinate table");
            Require(Close(x,coordinates[index+1]) && Close(y,coordinates[index+2]) && Close(z,coordinates[index+3]),
                    "Node coordinates or units differ from the mesh reader.");
        }
        return coordinates;
    }

    static bool PrismaticAxis(IBody2 body, int axis) {
        foreach (var face in Faces(body)) {
            var surface=face.IGetSurface();
            if(surface.IsPlane() && Math.Abs(Numbers(surface.PlaneParams)[axis])<1e-9) continue;
            if(surface.IsCylinder() && Math.Abs(Math.Abs(Numbers(surface.CylinderParams)[3+axis])-1)<1e-9) continue;
            return false;
        }
        return true;
    }

    static bool IsPlanarFreeEnd(IBody2 body,int axis,double stationMm,double bandMm) {
        double station=stationMm*0.001;
        double tolerance=Math.Min(bandMm*0.001,Math.Max(1e-8,Math.Abs(station)*1e-8));
        if(Math.Min(Math.Abs(ExtremeCoordinate(body,axis,-1)-station),Math.Abs(ExtremeCoordinate(body,axis,1)-station))>tolerance) return false;
        foreach(IEdge edge in (Array)body.GetEdges()) {
            var ends=edge.GetTwoAdjacentFaces2() as Array;
            if(ends==null || ends.Cast<object>().Count(x=>x!=null)!=2) continue;
            var trim=edge.GetCurveParams3(); var curve=edge.IGetCurve();
            if(Enumerable.Range(0,5).All(i=>Math.Abs(Numbers(curve.Evaluate2(trim.UMinValue+(trim.UMaxValue-trim.UMinValue)*i/4.0,0))[axis]-station)<=tolerance))
                return false;
        }
        return true;
    }

    static Dictionary<int,double[]> ShellEndNodes(ICWMesh mesh, double[] coordinates, IEdge[] edges, int axis,
            double stationMm, double bandMm, bool planar, out string method) {
        var associated=new HashSet<int>();
        int incomplete=0;
        foreach(var edge in edges) {
            int count;
            Array records=mesh.GetNodeDataFromEntity(edge,out count) as Array;
            if(records==null || count<=0 || records.Length!=4*count) {incomplete++; continue;}
            var values=Numbers(records);
            for(int i=0;i<values.Length;i+=4) associated.Add((int)values[i]);
        }
        if(!planar) Require(incomplete==0,"An edge node table is incomplete and the physical end is not a verified prismatic end plane.");
        var nodes=new Dictionary<int,double[]>();
        double station=stationMm*0.001;
        double planeTolerance=Math.Min(bandMm*0.001,Math.Max(1e-9,Math.Abs(station)*2e-7));
        for(int i=0;i<coordinates.Length;i+=4) {
            int id=(int)coordinates[i];
            bool onPlane=planar && Math.Abs(coordinates[i+axis+1]-station)<=planeTolerance;
            if(!onPlane && !associated.Contains(id)) continue;
            Require(id>0 && Math.Abs(coordinates[i+axis+1]-station)<=bandMm*0.001+1e-8
                    && (!planar || onPlane) && !nodes.ContainsKey(id),"End-entity nodes disagree with the physical end band.");
            nodes.Add(id,new[]{coordinates[i+1],coordinates[i+2],coordinates[i+3]});
        }
        Require(nodes.Count>0 && associated.All(nodes.ContainsKey),"End node numbers do not match the full mesh.");
        method=planar ? "verified extremal prismatic plane and native edge associations" : "native end-edge associations";
        return nodes;
    }
    static Dictionary<int,double[]> ShellEdgeNodes(ICWMesh mesh, double[] coordinates, IEdge[] edges) {
        var ids=new HashSet<int>();
        foreach (var edge in edges) {
            int count;
            var values=Numbers(mesh.GetNodeDataFromEntity(edge,out count));
            Require(count>0 && values.Length==count*4,"An approved CAD edge has no complete native node table.");
            for(int i=0;i<values.Length;i+=4) ids.Add(PositiveMeshIndex(values[i]));
        }
        var nodes=new Dictionary<int,double[]>();
        for(int i=0;i<coordinates.Length;i+=4)
            if (ids.Contains((int)coordinates[i]))
                nodes.Add((int)coordinates[i],new[]{coordinates[i+1],coordinates[i+2],coordinates[i+3]});
        Require(nodes.Count>0 && nodes.Count==ids.Count,"Approved edge node IDs differ from the full shell mesh.");
        return nodes;
    }

    static IEdge[] GravityRegion(IModelDoc2 doc,IBody2 body,ShellRequest request,bool support) {
        var ids=support?request.fixed_edge_ids:request.free_edge_ids;
        return ids!=null?ResolveFreeEdges(doc,body,ids):
            EndEdges(body,Axis(request.axis),support?request.fixed_mm:request.free_mm,request.end_band_mm);
    }

    static Dictionary<int,double[]> GravityRegionNodes(ICWMesh mesh,double[] coordinates, IModelDoc2 doc,IBody2 body,
            ShellRequest request,bool support,out string method) {
        var edges=GravityRegion(doc,body,request,support);
        if (request.fixed_edge_ids!=null) {
            method="native associations of approved CAD edges";
            return ShellEdgeNodes(mesh,coordinates,edges);
        }
        int axis=Axis(request.axis);
        double station=support?request.fixed_mm:request.free_mm;
        return ShellEndNodes(mesh,coordinates,edges,axis,station,request.end_band_mm,
            PrismaticAxis(body,axis) && IsPlanarFreeEnd(body,axis,station,request.end_band_mm),out method);
    }

    sealed class ShellFields {
        public int tip_node, tip_nodes, fixed_nodes;
        public double tip_along_gravity_mm, max_fixed_displacement_mm;
        public double[] tip_xyz_m, reaction_N;
        public SavedMaximum top_von_MPa, bottom_von_MPa;
        public string top_stress_error, bottom_stress_error, fixed_node_method, free_node_method;
    }

    static SavedMaximum ShellPeak(ICWStudy study,IFace2[] faces,int side,out string message) {
        message=null;
        try {
            int e;
            var raw=study.Results.GetStressForEntities3(true,(int)swsStressComponent_e.swsStressComponentVON,1,null,
                    faces.Cast<object>().ToArray(),(int)swsStrengthUnit_e.swsStrengthUnitNewtonPerSquareMillimeter,side,0,false,out e);
            Check(e,"Shell face stress");
            var pairs=Numbers(raw);
            Require(pairs.Length>=2 && pairs.Length%2==0,"Unexpected shell stress node/value layout.");
            int best=0;
            for(int i=0;i<pairs.Length;i+=2) {
                Require(Finite(pairs[i+1]) && pairs[i]>0 && pairs[i+1]>=0,"Invalid shell stress.");
                if(pairs[i+1]>pairs[best+1]) best=i;
            }
            double x,y,z; int node=(int)pairs[best];
            Check(study.Mesh.GetNodeLocation(node,out x,out y,out z),"Locate shell stress peak");
            return new SavedMaximum {node=node,value=pairs[best+1],xyz_m=new[]{x,y,z}};
        } catch(Exception ex) { message=ex.Message; return null; }
    }

    static ShellFields ReadShell(ICWStudy study, IModelDoc2 doc,IBody2 body, ShellRequest spec) {
        var coordinates=ShellMeshNodes(study.Mesh);
        string freeMethod,fixedMethod;
        var tips=GravityRegionNodes(study.Mesh,coordinates,doc,body,spec,false,out freeMethod);
        var fixedNodes=GravityRegionNodes(study.Mesh,coordinates,doc,body,spec,true,out fixedMethod);
        var result=new ShellFields {free_node_method=freeMethod,fixed_node_method=fixedMethod,tip_nodes=tips.Count,fixed_nodes=fixedNodes.Count,reaction_N=new double[3],tip_along_gravity_mm=double.NegativeInfinity};
        var direction=spec.gravity_m_s2.Select(x=>x/Norm(spec.gravity_m_s2)).ToArray();
        int e;
        var u=Numbers(study.Results.GetTranslationalDisplacement(1,null,0,out e)); Check(e,"Read shell translations");
        Require(u.Length%5==0,"Unexpected shell translation layout.");
        var seen=new HashSet<int>();
        int fixedTranslations=0;
        for(int i=0;i<u.Length;i+=5) {
            int n=(int)u[i];
            if(fixedNodes.ContainsKey(n)) {
                double motion=Math.Sqrt(u[i+1]*u[i+1]+u[i+2]*u[i+2]+u[i+3]*u[i+3]);
                Require(Finite(motion),"Invalid fixed-end displacement.");
                result.max_fixed_displacement_mm=Math.Max(result.max_fixed_displacement_mm,motion);
                fixedTranslations++;
            }
            if(!tips.ContainsKey(n)) continue;
            double d=u[i+1]*direction[0]+u[i+2]*direction[1]+u[i+3]*direction[2];
            Require(Finite(d) && seen.Add(n),"Invalid shell tip displacement.");
            if(d>result.tip_along_gravity_mm) { result.tip_along_gravity_mm=d;result.tip_node=n;result.tip_xyz_m=tips[n]; }
        }
        Require(seen.Count==tips.Count && Finite(result.tip_along_gravity_mm),"Incomplete shell tip field.");
        Require(fixedTranslations==fixedNodes.Count && result.max_fixed_displacement_mm<=1e-7+1e-6*Math.Abs(result.tip_along_gravity_mm),
                "Nodes classified on the fixed boundary have missing or nonzero prescribed translations.");
        var forces=Numbers(study.Results.GetReactionForcesAndMoments(1,null,0,out e)); Check(e,"Read shell reactions");
        Require(forces.Length%9==0,"Unexpected shell reaction layout.");
        seen.Clear();
        for(int i=0;i<forces.Length;i+=9) {
            int n=(int)forces[i]; if(!fixedNodes.ContainsKey(n)) continue;
            Require(seen.Add(n),"Duplicate shell reaction node.");
            for(int j=0;j<3;j++) result.reaction_N[j]+=forces[i+j+1];
        }
        Require(seen.Count==fixedNodes.Count && result.reaction_N.All(Finite),"Incomplete shell end reactions.");
        var faces=Faces(body);
        result.top_von_MPa=ShellPeak(study,faces,(int)swsShellFace_e.swsShellFace_Top,out result.top_stress_error);
        result.bottom_von_MPa=ShellPeak(study,faces,(int)swsShellFace_e.swsShellFace_Bottom,out result.bottom_stress_error);
        return result;
    }

    static void ShellGravity(string input,string directory) {
        var frozen=Path.Combine(directory,"request.json"); File.Copy(input,frozen);
        var r=ShellInput(frozen);
        string model=Path.Combine(directory,"shell_"+Guid.NewGuid().ToString("N").Substring(0,12)+".sldprt");
        File.Copy(r.model,model); File.SetAttributes(model,FileAttributes.Normal);
        Require(SameDigest(Hash(model),r.model_sha256),"Model changed during copying.");
        int elements,nodes,fixedCount,freeCount,shellCount,meshType;
        double area; string meshOnly=null, configuration=null;
        bool owned; var doc=OpenPart(model,false,out owned);
        ShellFields live;
        try {
            configuration=ActivateShellConfiguration(doc,r.configuration);
            var sm=sim.ActiveDoc.StudyManager;
            Require(sm.StudyCount==0,"Shell creation requires a part without an existing study.");
            var b=OneSheet(doc);var faces=Faces(b);
            area=faces.Sum(f=>f.GetArea()); Require(Finite(area) && area>0,"Invalid shell surface area.");
            var clamp=GravityRegion(doc,b,r,true); fixedCount=clamp.Length;
            var probe=GravityRegion(doc,b,r,false); freeCount=probe.Length;
            Require(!clamp.Any(edge=>probe.Any(candidate=>sw.IsSame(edge,candidate)==1)),
                    "A clamped edge also appears in the measurement region.");
            int e;var study=sm.CreateNewStudy3("StaticShell",0,0,out e);Check(e,"Create shell static study");
            Require(study.ConfigurationName==configuration,"Shell study was created in another configuration.");
            var opt=study.StaticStudyOptions; opt.LargeDisplacement2=false;opt.UseInertialRelief2=false;opt.UseSoftSpring2=false;opt.ResultFolder=directory;
            Require(!opt.LargeDisplacement2 && !opt.UseInertialRelief2 && !opt.UseSoftSpring2,"Shell static options differ.");
            Require(string.Equals(Path.GetFullPath(opt.ResultFolder).TrimEnd('\\'),directory.TrimEnd('\\'),
                    StringComparison.OrdinalIgnoreCase),"Shell result folder differs.");
            shellCount=ConfigureShells(study,faces,r.thickness_mm,r.material);
            ShellBoundary(study,doc,clamp,r.gravity_m_s2);
            meshType=study.MeshType;
            Require(meshType==(int)swsMeshType_e.swsMeshTypeSurfaces || meshType==(int)swsMeshType_e.swsMeshTypeMidSurface
                    || meshType==(int)swsMeshType_e.swsMeshTypeMixed,"Study did not select a shell-capable mesh.");
            Write(Path.Combine(directory,"definition.json"),new{surface_area_m2=area,face_count=faces.Length,mesh_type=meshType,shell_definitions=shellCount,fixed_edges=fixedCount,free_edges=freeCount,
                configuration,fixed_edge_ids=r.fixed_edge_ids,free_edge_ids=r.free_edge_ids,thickness_mm=r.thickness_mm,gravity_m_s2=r.gravity_m_s2});
            var mesh=study.Mesh;mesh.MesherType=0;mesh.Quality=1;
            Check(study.CreateMesh(0,r.mesh_mm,r.mesh_mm*0.05),"Mesh shell");
            elements=mesh.ElementCount;nodes=mesh.NodeCount;Require(elements>0 && nodes>0 && mesh.Quality==1 && !mesh.IsMeshFailed2,"Invalid shell mesh.");
            var before=Directory.GetFiles(directory,"*.cwr");if(before.Length==1) meshOnly=Hash(before[0]);
            Console.Error.WriteLine("Solving shell at "+r.mesh_mm+" mm with "+elements+" elements");
            Check(study.RunAnalysis(),"Solve shell study");
            live=ReadShell(study,doc,b,r);Write(Path.Combine(directory,"live.json"),live);
            ArchiveSolverLogs(directory);
            int err=0,warn=0;Require(doc.Save3(1,ref err,ref warn)&&err==0,"Saving shell study failed: "+err);
        } finally { if(owned)sw.CloseDoc(doc.GetTitle()); }
        var databases=Directory.GetFiles(directory,"*.cwr");Require(databases.Length==1,"Expected one new shell result database.");
        var cwr=databases[0];var cwrHash=Hash(cwr);Require(meshOnly==null || !SameDigest(cwrHash,meshOnly),"Shell result database did not change after mesh.");
        doc=OpenPart(model,true,out owned);
        ShellFields reopened;
        try {
            ActivateShellConfiguration(doc,configuration);
            var sm=sim.ActiveDoc.StudyManager;Require(sm.StudyCount==1,"Reopened shell study count differs.");sm.ActiveStudy=0;
            var study=sm.GetStudy(0);Require(study.Name=="StaticShell" && study.ConfigurationName==configuration &&
                study.Mesh.NodeCount==nodes && study.Mesh.ElementCount==elements,"Reopened shell mesh or configuration differs.");
            var manager=study.ShellManager;
            Require(manager.ShellCount==shellCount,"Reopened shell definition count differs.");
            for(int i=0;i<shellCount;i++){
                int error;
                var shell=manager.GetShellAt(i,out error); Check(error,"Reopen shell");
                CheckShellDefinition(shell,r.thickness_mm,r.material);
            }
            reopened=ReadShell(study,doc,OneSheet(doc),r);
        } finally {if(owned)sw.CloseDoc(doc.GetTitle());}
        Require(reopened.tip_node==live.tip_node && reopened.fixed_nodes==live.fixed_nodes && reopened.tip_nodes==live.tip_nodes
                && reopened.tip_xyz_m.Zip(live.tip_xyz_m,Close).All(k=>k) && Close(reopened.tip_along_gravity_mm,live.tip_along_gravity_mm)
                && reopened.reaction_N.Zip(live.reaction_N,Close).All(k=>k),"Shell displacement or reactions differ on reopen.");
        bool topMatch=live.top_von_MPa!=null && reopened.top_von_MPa!=null && SameMaximum(live.top_von_MPa,reopened.top_von_MPa);
        bool bottomMatch=live.bottom_von_MPa!=null && reopened.bottom_von_MPa!=null && SameMaximum(live.bottom_von_MPa,reopened.bottom_von_MPa);
        var weight=r.gravity_m_s2.Select(v=>v*r.material.density_kg_m3*area*r.thickness_mm*0.001).ToArray();
        Require(SameDigest(Hash(r.model),r.model_sha256) && SameDigest(Hash(cwr),cwrHash),"Source part or result database changed during shell readback.");
        var summary=new{model=model,model_sha256=Hash(model),input_model_sha256=r.model_sha256,request_sha256=Hash(frozen),cwr=cwr,cwr_sha256=cwrHash,
            study="StaticShell",configuration,end_node_selection=reopened.free_node_method,thickness_mm=r.thickness_mm,thickness_source=r.thickness_source,mesh_mm=r.mesh_mm,nodes=nodes,elements=elements,mesh_type=meshType,
            shell_definitions=shellCount,surface_area_m2=area,fixed_edges=fixedCount,free_edges=freeCount,expected_gravity_N=weight,
            force_residual_ratio=ForceRatio(reopened.reaction_N,weight),top_stress_reopened=topMatch,bottom_stress_reopened=bottomMatch,live=live,reopened=reopened};
        Write(Path.Combine(directory,"shell-result.json"),summary);Console.WriteLine(Json.Serialize(summary));
    }
}
