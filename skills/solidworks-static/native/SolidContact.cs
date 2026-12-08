using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    class ContactSideReading {
        public IFace2 face;
        public IBody2 body;
        public Dictionary<int,double[]> nodes;
        public HashSet<int> support = new HashSet<int>();
        public HashSet<int> fixedNodes = new HashSet<int>();
        public double[] applied = new double[3], reaction = new double[3], contact, residual;

        public ContactSideReading(ICWStudy study, object entity) {
            face = entity as IFace2;
            Require(face != null, "Contact must select one face per side.");
            body = face.IGetBody();
            nodes = Nodes(study.Mesh,face);
        }
    }

    class ContactProbeReading {
        public int node;
        public string body;
        public double[] xyz_mm, displacement_mm;
        public double coordinate_error_mm;
    }

    static ContactProbeReading ReadContactNode(ContactSideReading side, double[] point, double tolerance,
                                                Dictionary<int,double[]> displacement) {
        var matches = side.nodes.Where(n => VectorDifference(n.Value.Select(x=>1000*x).ToArray(),point)<=tolerance).ToArray();
        Require(matches.Length==1, "Requested contact-face node matched "+matches.Length+" nodes on "+side.body.Name+".");
        var hit=matches[0];
        var xyz=hit.Value.Select(x=>1000*x).ToArray();
        return new ContactProbeReading {node=hit.Key,body=side.body.Name,xyz_mm=xyz,
            coordinate_error_mm=VectorDifference(xyz,point),displacement_mm=displacement[hit.Key]};
    }

    static ContactSideReading ContactEntityOwner(ContactSideReading[] sides,object entity) {
        IBody2 b=null;
        var face=entity as IFace2; var edge=entity as IEdge; var vertex=entity as IVertex;
        if(face!=null) b=face.IGetBody();
        else if(edge!=null) b=edge.GetBody();
        else if(vertex!=null) b=((Array)vertex.GetAdjacentFaces()).Cast<IFace2>().First().IGetBody();
        Require(b!=null,"Expected a load or support on solid geometry.");
        var owners=sides.Where(s=>sw.IsSame(b,s.body)==1).ToArray();
        Require(owners.Length==1,"Boundary does not uniquely belong to one of the two contact bodies.");
        return owners[0];
    }

    static object ContactBoundaryData(IModelDoc2 doc,ICWStudy st,ContactSideReading[] sides) {
        var boundaries=new List<object>();
        var lm=st.LoadsAndRestraintsManager;
        int forces=0;
        for(int i=0;i<lm.Count;i++){
            int ec,sel;
            var item=lm.GetLoadsAndRestraints(i,out ec); Check(ec,"Read contact-study boundary");
            if(item.State!=0) continue;
            var restraint=item as ICWRestraint;
            if(restraint!=null) {
                int type=restraint.RestraintType;
                Require(type==0||type==3,"Only fixed or roller/sliding face fixtures are supported.");
                var faces=new List<object>();
                foreach(var entity in SavedBoundarySelections(item,null)){
                    var face=entity as IFace2;
                    Require(face!=null && (type==0 || face.IGetSurface().IsPlane()),"Expected fixed faces or planar roller faces.");
                    var side=ContactEntityOwner(sides,face);
                    var ids=Nodes(st.Mesh,face);
                    side.support.UnionWith(ids.Keys);
                    if(type==0) side.fixedNodes.UnionWith(ids.Keys);
                    faces.Add(new{body=side.body.Name,nodes=ids.Count,area_m2=face.GetArea(),
                        normal=face.IGetSurface().IsPlane()?Numbers(face.Normal):null,box_m=Numbers(face.GetBox())});
                }
                Require(faces.Count>0,"Empty fixture scope.");
                boundaries.Add(new{name=item.Name,kind="fixture",restraint_type=type,state_raw=item.State,faces});
                continue;
            }
            var force=item as ICWForce;
            Require(force!=null && force.ForceType==0 && force.Unit==0 && !force.IncludeNonUniformDistribution2,
                "Expected one uniform selected-direction force in N.");
            var reference=item.GetReferenceGeometry(out sel);
            Require(reference!=null && sw.IsSame(reference,GlobalXY(doc))==1,"Force directions must use the model global XY plane.");
            var entities=SavedBoundarySelections(item,reference).Where(entity=>sw.IsSame(entity,reference)!=1).ToArray();
            Require(entities.Length==1,"Expected a single selected load entity.");
            bool x,y,z; double fx,fy,fz;
            force.GetForceComponentValues2(out x,out y,out z,out fx,out fy,out fz);
            var applied=new[]{x?fx:0,y?fy:0,z?fz:0};
            force.GetMomentComponentValues2(out x,out y,out z,out fx,out fy,out fz);
            Require(!(x||y||z) && applied.All(Finite) && Norm(applied)>0,"Expected a nonzero force and no applied moment.");
            var loaded=ContactEntityOwner(sides,entities[0]);
            loaded.applied=applied;
            boundaries.Add(new{name=item.Name,kind="force",body=loaded.body.Name,force_N=applied,state_raw=item.State});
            forces++;
        }
        Require(forces==1,"Select a two-body study loaded by one uniform force.");
        Require(!sides[0].support.Overlaps(sides[1].support),"Support groups on different solids share mesh nodes.");
        return boundaries;
    }

    static Dictionary<int,double[]> ContactValues(object raw,int stride) {
        var data=Numbers(raw);
        Require(data.Length>0 && data.Length%stride==0,"Unexpected vector result layout.");
        var table=new Dictionary<int,double[]>();
        for(int i=0;i<data.Length;i+=stride) {
            var vector=new[]{data[i+1],data[i+2],data[i+3]};
            Require(vector.All(Finite),"Invalid native vector.");
            table.Add(PositiveMeshIndex(data[i]),vector);
        }
        return table;
    }

    static double[] ContactSum(Dictionary<int,double[]> table,HashSet<int> nodes) {
        return Enumerable.Range(0,3).Select(i=>nodes.Sum(n=>table[n][i])).ToArray();
    }

    class ContactGapReading {
        public string name;
        public ContactProbeReading source, target;
        public double initial_gap_mm, linearized_gap_mm;
        public double[] normal;
    }

    static List<ContactGapReading> ContactGaps(object raw,ContactSideReading[] sides,double tol,Dictionary<int,double[]> u) {
        var list=raw as IList; Require(list!=null,"gap_probes must be an array.");
        var normal=Numbers(sides[1].face.Normal);
        Require(sides[1].face.IGetSurface().IsPlane() && Math.Abs(Norm(normal)-1)<1e-7,
            "Gap witnesses need a planar target with an outward unit normal.");
        var rows=new List<ContactGapReading>();
        foreach(var obj in list){
            var f=ObjectAt(obj,"gap_probe");Keys(f,"name source_xyz_mm target_xyz_mm");
            var s=ReadContactNode(sides[0],FaceForceVector(f["source_xyz_mm"],"source_xyz_mm"),tol,u);
            var t=ReadContactNode(sides[1],FaceForceVector(f["target_xyz_mm"],"target_xyz_mm"),tol,u);
            var sep=s.xyz_mm.Zip(t.xyz_mm,(a,b)=>a-b).ToArray();
            double g0=sep.Zip(normal,(a,b)=>a*b).Sum();
            Require(VectorDifference(sep,normal.Select(n=>n*g0).ToArray())<=2*tol && g0>=-2*tol,
                "Gap nodes must project to the same point along the outward target normal.");
            var du=s.displacement_mm.Zip(t.displacement_mm,(a,b)=>a-b).ToArray();
            rows.Add(new ContactGapReading{name=TextField(f,"name"),source=s,target=t,initial_gap_mm=g0,
                linearized_gap_mm=g0+du.Zip(normal,(a,b)=>a*b).Sum(),normal=normal});
        }
        return rows;
    }

    static int? ActiveContactCount(string listing,int nodes) {
        if(listing==null) return null;
        var text=File.ReadAllText(listing);
        var mesh=Regex.Match(text,@"\(NUMNP\)\s*=\s*(\d+)");
        if(mesh.Success) Require(int.Parse(mesh.Groups[1].Value)==nodes,"Solver listing mesh node count differs.");
        string heading="FORCES ON THE ACTIVE CONTACT ELEMENT(S)";
        int at=text.LastIndexOf(heading,StringComparison.Ordinal);
        if(at<0 || !mesh.Success) return null;
        string table=text.Substring(at);
        var total=Regex.Match(table,@"TOTAL NUMBER OF ACTIVE CONTACT ELEMENT\(S\)\s*=\s*(\d+)");
        Require(total.Success,"Missing active contact element total.");
        int active=int.Parse(total.Groups[1].Value);
        var rows=Regex.Matches(table.Substring(0,total.Index),@"(?m)^\s*(\d+)\s+\d+\s+\d+\s+[-+.\d]+E[-+]\d+");
        Require(rows.Cast<Match>().Select(m=>m.Groups[1].Value).Distinct().Count()==active,
            "Final active contact rows do not match the printed count.");
        return active;
    }

    static double[] ContactPressure(ICWResults results,out int error) {
        try {
            var plot=results.CreatePlot(2,13,3,false,out error);
            if(error!=0 || plot==null) return null;
            error=plot.ActivatePlot();
            if(error!=0) return null;
            var cp=Numbers(plot.GetMinMaxResultValues(out error));
            return error==0 && cp.Length==4 && cp.All(Finite) ? cp : null;
        } catch(COMException ex) { error=ex.ErrorCode; return null; }
    }

    static void ReadContactPair(string input,string dir) {
        var r=ReadObject(input);
        Keys(r,"model model_sha256 cwr cwr_sha256 study configuration probe_side probe_body probe_xyz_mm node_tolerance_mm balance_relative_tolerance",
            "gap_probes listing listing_sha256");
        Require(r.ContainsKey("listing")==r.ContainsKey("listing_sha256"),"Supply both listing and listing_sha256.");
        string model=Path.GetFullPath(TextField(r,"model")),cwr=Path.GetFullPath(TextField(r,"cwr"));
        string listing=r.ContainsKey("listing")?Path.GetFullPath(TextField(r,"listing")):null;
        string modelHash=TextField(r,"model_sha256"),cwrHash=TextField(r,"cwr_sha256");
        string listingHash=listing==null?null:TextField(r,"listing_sha256");
        Require(SameDigest(Hash(model),modelHash)&&SameDigest(Hash(cwr),cwrHash)
                &&(listing==null||SameDigest(Hash(listing),listingHash)),"Pinned model, CWR or OUT differs.");
        Require(listing==null||string.Equals(Path.GetFileName(listing),Path.ChangeExtension(Path.GetFileName(cwr),".OUT"),StringComparison.OrdinalIgnoreCase),
            "OUT must have the same result basename as the CWR.");
        double tol=Number(r["node_tolerance_mm"],"node_tolerance_mm"),balanceTol=Number(r["balance_relative_tolerance"],"balance_relative_tolerance");
        Require(tol>0&&balanceTol>0,"Use positive coordinate and force tolerances.");
        string role=TextField(r,"probe_side");Require(role=="source"||role=="target","probe_side must be source or target.");
        Require(sw.GetOpenDocumentByName(model)==null,"Independent contact readback needs the on-disk model closed before reopening.");
        var previous=sw.IActiveDoc2;
        bool owned,passed=false;object result;
        var doc=OpenPart(model,true,out owned);
        try{
            var st=SelectSavedStudy(doc,TextField(r,"study"),TextField(r,"configuration"));
            var o=st.StaticStudyOptions;
            var actual=Path.Combine(o.ResultFolder,Path.GetFileNameWithoutExtension(model)+"-"+st.Name+".CWR");
            Require(string.Equals(Path.GetFullPath(actual),cwr,StringComparison.OrdinalIgnoreCase),"Selected study points to a different CWR.");
            Require(!o.LargeDisplacement2&&!o.UseSoftSpring2&&!o.UseInertialRelief2&&!o.IgnoreClearanceForSurfaceContact2
                    &&!o.IncludeGlobalFriction2&&!o.UseInPlaneEffect2&&!o.CheckFlowPressure2&&o.ThermalResults==0,
                "Expected small-displacement, frictionless, mechanical loading with initial clearance and no soft springs or inertia relief.");
            var cm=st.ContactManager;
            Require(Bodies(doc).Length==2 && cm.ContactSetCount==1,"Expected two solid bodies and one local contact set.");
            var defaults=Enumerable.Range(0,cm.ContactComponentCount).Select(i=>cm.GetContactComponentAt(i)).ToArray();
            Require(defaults.All(c=>c.GlobalContact2),"Component contact override found outside the selected local pair.");
            var pair=cm.GetContactSetAt(0);
            Require(pair.ContactSetType==0 && pair.Options==2 && !pair.IncludeFriction2 && pair.SourceEntityCount==1 && pair.TargetEntityCount==1,
                "Expected one frictionless surface-to-surface no-penetration face pair.");
            int sel,ec,global,compat;cm.GetGlobalContact(out global,out compat);
            var sides=new[]{new ContactSideReading(st,pair.GetSourceEntityAt(0,out sel)),new ContactSideReading(st,pair.GetTargetEntityAt(0,out sel))};
            Require(sw.IsSame(sides[0].body,sides[1].body)!=1 && !sides[0].nodes.Keys.Intersect(sides[1].nodes.Keys).Any(),
                "Independent contact faces must belong to different solids and have disjoint node identities.");
            var boundaries=ContactBoundaryData(doc,st,sides);
            var res=st.Results;Require(res!=null,"Missing static contact results.");
            var u=ContactValues(res.GetTranslationalDisplacement(1,null,0,out ec),5);Check(ec,"Read nodal displacements (mm)");
            var rf=ContactValues(res.GetReactionForcesAndMoments(1,null,0,out ec),9);Check(ec,"Read reactions (N)");
            int? active=ActiveContactCount(listing,st.Mesh.NodeCount);
            var forceCodes=new List<int>();
            foreach(var side in sides){
                double[] force;
                try { force=Numbers(res.GetContactForcesAndFriction(1,null,new object[]{side.face},0,0,out ec)); }
                catch(COMException ex) { ec=ex.ErrorCode; force=new double[0]; }
                forceCodes.Add(ec);
                if(ec==0 && force.Length==4 && force.All(Finite)) side.contact=force.Take(3).ToArray();
                else if(active==0) side.contact=new double[3];
                side.reaction=ContactSum(rf,side.support);
                if(side.contact!=null)
                    side.residual=Enumerable.Range(0,3).Select(i=>side.applied[i]+side.reaction[i]+side.contact[i]).ToArray();
            }
            var checkedSide=sides[role=="source"?0:1];
            Require(checkedSide.body.Name==TextField(r,"probe_body"),"Probe side belongs to another CAD body.");
            var probe=ReadContactNode(checkedSide,FaceForceVector(r["probe_xyz_mm"],"probe_xyz_mm"),tol,u);
            var gaps=r.ContainsKey("gap_probes")?ContactGaps(r["gap_probes"],sides,tol,u):null;
            var cp=ContactPressure(res,out ec);
            bool hasForces=sides.All(s=>s.contact!=null);
            var pairResidual=hasForces?sides[0].contact.Zip(sides[1].contact,(a,b)=>a+b).ToArray():null;
            var globalResidual=Enumerable.Range(0,3).Select(i=>sides.Sum(x=>x.applied[i]+x.reaction[i])).ToArray();
            double scale=sides.Sum(x=>Norm(x.applied));
            double? relative=hasForces?(double?)new[]{Norm(pairResidual),Norm(globalResidual),Norm(sides[0].residual),Norm(sides[1].residual)}.Max()/scale:null;
            bool noContactForce=hasForces && sides.All(s=>Norm(s.contact)<=scale*balanceTol);
            bool positivePressure=cp!=null && cp[1]>=0 && cp[3]>0;
            bool zeroPressure=cp!=null && cp[1]==0 && cp[3]==0;
            bool separatedAtProbes=gaps!=null && gaps.Count>0 && gaps.All(g=>g.linearized_gap_mm>2*tol);
            string activity="undetermined";
            if(active!=0 && positivePressure && hasForces && sides.All(s=>Norm(s.contact)>0)) activity="active";
            if(noContactForce && (active==0 && (cp==null||zeroPressure)
                                  || active==null && zeroPressure && separatedAtProbes))
                activity="no_active_contact_detected";
            passed=activity!="undetermined" && relative.HasValue && relative.Value<=balanceTol;
            result=new{model_sha256=modelHash,cwr_sha256=cwrHash,listing_sha256=listingHash,study=st.Name,configuration=st.ConfigurationName,step=1,
                nodes=st.Mesh.NodeCount,elements=st.Mesh.ElementCount,contact_name=pair.ContactName,contact_type=pair.ContactSetType,
                contact_option=pair.Options,contact_state_raw=pair.State,friction=pair.IncludeFriction2,global_contact_raw=global,mesh_compatibility=compat,
                global_entries=defaults.Select(c=>new{name=c.ContactName,type=c.ContactComponentType,global=c.GlobalContact2,state_raw=c.State}).ToArray(),
                active_contact_elements=active,contact_activity=activity,
                listing_status=listing==null?"not_supplied":(active.HasValue?"count_verified":"unsupported_listing"),
                contact_force_return_codes=forceCodes,contact_pressure_return_code=ec,separated_at_probes=separatedAtProbes,
                boundaries,sides=sides.Select((side,i)=>new{role=i==0?"source":"target",body=side.body.Name,face_box_m=Numbers(side.face.GetBox()),
                    face_nodes=side.nodes.Count,applied_N=side.applied,contact_N=side.contact,support_N=side.reaction,support_nodes=side.support.Count,
                    fixed_face_reaction_N=ContactSum(rf,side.fixedNodes),fixed_face_nodes=side.fixedNodes.Count,body_equilibrium_residual_N=side.residual}).ToArray(),
                probe_side=role,probe,gap_probes=gaps,pressure_min_MPa=cp==null?(double?)null:cp[1],pressure_max_MPa=cp==null?(double?)null:cp[3],
                pressure_min_node=positivePressure?(int?)PositiveMeshIndex(cp[0]):null,pressure_max_node=positivePressure?(int?)PositiveMeshIndex(cp[2]):null,
                action_reaction_residual_N=pairResidual,external_equilibrium_residual_N=globalResidual,
                max_relative_force_residual=relative,balance_relative_tolerance=balanceTol,passed};
        }finally{
            if(owned)sw.CloseDoc(doc.GetTitle());
            if(previous!=null){int ec=0;sw.ActivateDoc3(previous.GetTitle(),false,0,ref ec);}
        }
        Require(SameDigest(Hash(model),modelHash)&&SameDigest(Hash(cwr),cwrHash)
                &&(listing==null||SameDigest(Hash(listing),listingHash)),"Contact readback changed an input.");
        Write(Path.Combine(dir,"contact-pair.json"),result);
        Require(passed,"Contact activity or signed force balance lacks sufficient evidence.");
    }
}
