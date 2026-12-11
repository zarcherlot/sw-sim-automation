using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    sealed class BoltBearing {
        public IEdge edge;
        public IFace2 face;
        public double[] center_m, normal;
        public double hole_radius_m, bearing_radius_m;
    }

    static double BoltDot(double[] a, double[] b) {
        return a.Zip(b,(left,right)=>left*right).Sum();
    }

    static object AssemblyCircularEdge(IModelDoc2 doc, IEdge edge, IComponent2 owner) {
        var circle=Numbers(edge.IGetCurve().CircleParams);
        Require(circle.Length==7 && circle.All(Finite) && circle[6]>0,"Invalid assembly circular edge.");
        return new {edge_id=Convert.ToBase64String((byte[])doc.Extension.GetPersistReference3(edge)),
            center_m=AssemblyGlobalVector(circle.Take(3).ToArray(),owner,true),
            axis=AssemblyGlobalVector(circle.Skip(3).Take(3).ToArray(),owner,false),radius_m=circle[6]};
    }

    static IEdge ResolveAssemblyBoltEnd(IModelDoc2 doc, AssemblyBoltEnd end) {
        int status;
        var edge=doc.Extension.GetObjectByPersistReference3(DecodeCadId(end.id),out status) as IEdge;
        Require(status==0 && edge!=null && AssemblyEntityInstance(edge)==end.instance,
            "Bolt edge does not resolve to its approved instance: "+end.instance+" (status "+status+").");
        return edge;
    }

    static BoltBearing ReadBoltBearing(IModelDoc2 doc, AssemblyBoltEnd end, double diameter_mm, double shank_mm) {
        var edge=ResolveAssemblyBoltEnd(doc,end);
        var owner=AssemblyEntityOwner(edge);
        var curve=edge.IGetCurve();
        Require(curve.IsCircle(),"A supported bolt anchor is a circular hole rim: "+end.instance);
        var circle=Numbers(curve.CircleParams);
        var faces=(edge.GetTwoAdjacentFaces2() as Array).Cast<IFace2>().ToArray();
        var face=faces.SingleOrDefault(f=>f!=null && f.IGetSurface().IsPlane());
        Require(face!=null && AssemblyEntityInstance(face)==end.instance &&
            faces.Any(f=>f.IGetSurface().IsCylinder()),"The bolt rim requires a planar annular bearing seat and cylindrical bore.");
        var seatEdges=((Array)face.GetEdges()).Cast<IEdge>().ToArray();
        Require(seatEdges.Length==2 && seatEdges.All(e=>e.IGetCurve().IsCircle()) &&
            seatEdges.Count(e=>sw.IsSame(e,edge)==1)==1,"The bearing seat needs two concentric circular CAD edges.");
        var outer=Numbers(seatEdges.Single(e=>sw.IsSame(e,edge)!=1).IGetCurve().CircleParams);
        double bearing=diameter_mm/2000;
        Require(Norm(outer.Take(3).Zip(circle.Take(3),(a,b)=>a-b).ToArray())<=1e-8 &&
            shank_mm/2000<=circle[6] && bearing>circle[6]+1e-8 && bearing<outer[6]-1e-8,
            "The bolt shank and imprint must fit the approved bore and bearing seat.");
        return new BoltBearing {edge=edge,face=face,hole_radius_m=circle[6],bearing_radius_m=bearing,
            center_m=AssemblyGlobalVector(circle.Take(3).ToArray(),owner,true),
            normal=AssemblyGlobalVector(Numbers(face.Normal),owner,false)};
    }

    static double[] AssemblyBoltAxis(BoltBearing head, BoltBearing nut) {
        var span=head.center_m.Zip(nut.center_m,(a,b)=>a-b).ToArray();
        double length=Norm(span);
        Require(length>1e-8,"Bolt head and nut must be on separated bearing seats.");
        var axis=span.Select(value=>value/length).ToArray();
        Require(Norm(BendingCross(span,head.normal))<=1e-8 && Norm(BendingCross(span,nut.normal))<=1e-8 &&
            BoltDot(head.normal,axis)>.999999 && BoltDot(nut.normal,axis)<-.999999,
            "The bolt requires coaxial hole rims on oppositely facing outer bearing seats.");
        return axis;
    }

    static void AddAssemblyBolts(IModelDoc2 doc, ICWStudy study, NewAssemblyStaticInputs input, string directory) {
        var anchors=input.bolts.Select(request=>{
            var head=ReadBoltBearing(doc,request.head,request.head_mm,request.shank_mm);
            var nut=ReadBoltBearing(doc,request.nut,request.nut_mm,request.shank_mm);
            AssemblyBoltAxis(head,nut);
            return new[]{head,nut};
        }).ToArray();
        if (anchors.Length>1)
            Require(!anchors[0].Any(first=>anchors[1].Any(second=>
                AssemblyEntityInstance(first.edge)==AssemblyEntityInstance(second.edge) && sw.IsSame(first.edge,second.edge)==1)),
                "Two native bolts cannot share a hole rim.");
        for (int i=0;i<anchors.Length;i++)
            AddAssemblyBolt(study,input.material,input.bolts[i],anchors[i][0],anchors[i][1],directory,
                anchors.Length==1 ? "" : "-"+(i+1));
    }

    static void AddAssemblyBolt(ICWStudy study, MaterialInput material, AssemblyBoltInput request,
            BoltBearing head, BoltBearing nut, string directory, string suffix) {
        int code=0;
        var bolt=study.LoadsAndRestraintsManager.AddBoltConnector((int)swsBoltType_e.swsBoltTypeStandardOrCounterboreNut,
            new object[]{head.edge},new object[]{nut.edge},ref code);
        Write(Path.Combine(directory,"add-bolt"+suffix+".json"),new {code});
        Check(code,"Create native bolt");
        Require(bolt!=null,"Native bolt connector is unavailable.");
        bolt.BoltConnectorBeginEdit();
        bool setCoupling=bolt.AllowDistributedCoupling2;
        if (setCoupling)
            bolt.ConnectionType=(int)swsConnectorConnectionType_e.swsConnectorConnectionType_Rigid;
        bolt.BoltUnit=AssemblySI;
        bolt.HeadDiameterUnit=DisplacementMillimetres;
        bolt.NutDiameterUnit=DisplacementMillimetres;
        bolt.BoltShankDiameterUnit=DisplacementMillimetres;
        bolt.SameHeadAndNutDiameter=request.head_mm==request.nut_mm;
        bolt.HeadDiameterValue=request.head_mm;
        if (!bolt.SameHeadAndNutDiameter) bolt.NutDiameterValue=request.nut_mm;
        bolt.BoltShankDiameterValue=request.shank_mm;
        bolt.MaterialType=(int)swsBoltMaterialType_e.swsBoltMaterialTypeCustom;
        bolt.MaterialSource=(int)swsBoltMaterialSource_e.swsBoltMaterialSourceCustomDefined;
        bolt.MaterialUnit=AssemblySI;
        bolt.YoungModulus=material.young_pa;
        bolt.PoissonsRatio=material.poisson;
        bolt.IncludeMass=false;
        bolt.IncludeTightFit=false;
        bolt.IncludeBoltSeries=false;
        bolt.IncludeSymmetricalBolt=false;
        bolt.IncludeStrengthData=false;
        bolt.PreLoadForceType=(int)swsPreloadForce_e.swsPreloadForceAxial;
        bolt.PreLoadForceValue=request.preload_N;
        code=bolt.BoltConnectorEndEdit();
        Write(Path.Combine(directory,"commit-bolt"+suffix+".json"),new {code,requested_coupling="rigid",explicit_coupling_set=setCoupling});
        Check(code,"Save native bolt settings");
    }

    static object ReadAssemblyBoltDefinition(IModelDoc2 doc, ICWLoadsAndRestraints item, NewAssemblyStaticInputs input,
            AssemblyStaticDefinition readback, Dictionary<string,object> approvedIds, string prefix) {
        var bolt=(ICWBoltConnector)item;
        Require(bolt.BoltType==(int)swsBoltType_e.swsBoltTypeStandardOrCounterboreNut &&
            bolt.PreLoadForceType==(int)swsPreloadForce_e.swsPreloadForceAxial && bolt.BoltUnit==AssemblySI &&
            bolt.MaterialType==(int)swsBoltMaterialType_e.swsBoltMaterialTypeCustom && bolt.MaterialUnit==AssemblySI &&
            bolt.HeadDiameterUnit==DisplacementMillimetres && bolt.NutDiameterUnit==DisplacementMillimetres &&
            bolt.BoltShankDiameterUnit==DisplacementMillimetres && Close(bolt.YoungModulus,input.material.young_pa) &&
            Close(bolt.PoissonsRatio,input.material.poisson) &&
            !bolt.IncludeMass && !bolt.IncludeTightFit && !bolt.IncludeBoltSeries && !bolt.IncludeSymmetricalBolt &&
            !bolt.IncludeStrengthData && item.EntityCount==2,"Unexpected saved bolt type, units, material or coupling.");
        var selections=Enumerable.Range(0,item.EntityCount).Select(slot=>{
            int code;
            var edge=item.GetEntityAt(slot,out code) as IEdge;
            return new {slot,code,edge};
        }).Where(selection=>selection.edge!=null).ToArray();
        var matches=Enumerable.Range(0,input.bolts.Length).Where(index=>{
            var approved=input.bolts[index].nut;
            var rim=ResolveAssemblyBoltEnd(doc,approved);
            return selections.Any(selection=>AssemblyEntityInstance(selection.edge)==approved.instance && sw.IsSame(selection.edge,rim)==1);
        }).ToArray();
        Require(matches.Length==1,"Native bolt nut rim does not identify a unique approved connector: "+item.Name);
        int requestIndex=matches[0];
        var request=input.bolts[requestIndex];
        var head=ReadBoltBearing(doc,request.head,request.head_mm,request.shank_mm);
        var nut=ReadBoltBearing(doc,request.nut,request.nut_mm,request.shank_mm);
        var axis=AssemblyBoltAxis(head,nut);
        bool headRead=false;
        var selected=selections.Select(selection=>{
            var instance=AssemblyEntityInstance(selection.edge);
            bool isHead=instance==request.head.instance && sw.IsSame(selection.edge,head.edge)==1;
            Require(isHead || (instance==request.nut.instance && sw.IsSame(selection.edge,nut.edge)==1),
                "Native bolt selection differs from the approved rims.");
            headRead|=isHead;
            return AssemblyDefinitionSelection(doc,selection.edge,selection.code,prefix+"/"+selection.slot,readback.record,approvedIds);
        }).ToArray();
        var nativeAxis=Numbers(item.GetDirection());
        Require(nativeAxis.Length==3 && nativeAxis.All(Finite) && nativeAxis.Zip(axis,Close).All(same=>same),
            "The saved bolt direction differs from the approved nut-to-head axis.");
        Require(readback.bolt_names[requestIndex]==null && !readback.bolt_names.Contains(item.Name,StringComparer.Ordinal),
            "Two native definitions identify the same approved bolt or connector name.");
        readback.bolt_names[requestIndex]=item.Name;
        var parameters=new {kind="bolt",nut_instance=request.nut.instance,native_axis_nut_to_head=nativeAxis,
            head_diameter_mm=bolt.HeadDiameterValue,
            nut_diameter_mm=bolt.SameHeadAndNutDiameter ? bolt.HeadDiameterValue : bolt.NutDiameterValue,
            shank_diameter_mm=bolt.BoltShankDiameterValue,preload_N=bolt.PreLoadForceValue};
        if (input.bolts.Length==1) return new {name=item.Name,type=item.Type,state=item.State,selected,parameters};
        return new {name=item.Name,type=item.Type,state=item.State,selected,parameters=new {
            parameters.kind,parameters.nut_instance,parameters.native_axis_nut_to_head,parameters.head_diameter_mm,
            parameters.nut_diameter_mm,parameters.shank_diameter_mm,parameters.preload_N,request_index=requestIndex,
            head_instance=request.head.instance,approved_head_edge_id=request.head.id,approved_nut_edge_id=request.nut.id,
            native_head_selection_read=headRead,young_pa=bolt.YoungModulus,poisson=bolt.PoissonsRatio}};
    }

    static object BoltImprint(IModelDoc2 doc, ICWMesh mesh, BoltBearing bearing, AssemblyBoltEnd approved,
            Dictionary<int,double[]> positions) {
        const double tolerance_m=2e-8;
        var nodes=Nodes(mesh,bearing.face);
        var ring=nodes.Select(node=>new {id=node.Key,offset=node.Value.Zip(bearing.center_m,(a,b)=>a-b).ToArray()})
            .Where(node=>Math.Abs(BoltDot(node.offset,bearing.normal))<=tolerance_m &&
                Math.Abs(Norm(node.offset)-bearing.bearing_radius_m)<=tolerance_m).OrderBy(node=>node.id).ToArray();
        Require(ring.Length>=6 && ring.All(node=>positions.ContainsKey(node.id) &&
            nodes[node.id].Zip(positions[node.id],Close).All(equal=>equal)),
            "The reopened CWR does not show a complete bearing imprint on "+approved.instance);
        var start=ring[0].offset;
        var angles=ring.Select(node=>Math.Atan2(BoltDot(bearing.normal,BendingCross(start,node.offset)),BoltDot(start,node.offset)))
            .OrderBy(value=>value).ToArray();
        var gap=angles.Skip(1).Concat(new[]{angles[0]+2*Math.PI}).Zip(angles,(next,current)=>next-current).Max();
        Require(gap<Math.PI,"The saved bearing nodes do not surround the approved bolt axis: "+approved.instance);
        return new {instance=approved.instance,approved_edge_id=approved.id,
            resolved_edge_id=Convert.ToBase64String((byte[])doc.Extension.GetPersistReference3(bearing.edge)),
            bearing_face_id=AssemblyFaceId(doc,bearing.face),bearing.center_m,bearing.normal,bearing.hole_radius_m,
            bearing.bearing_radius_m,max_angular_gap_rad=gap,node_ids=ring.Select(node=>node.id).ToArray()};
    }

    static object ReadAssemblyBoltResults(IModelDoc2 doc, ICWStudy study, AssemblyStaticInputs input, AssemblyBoltInput request,
            string name, Dictionary<int,double[]> positions, string digest) {
        var head=ReadBoltBearing(doc,request.head,request.head_mm,request.shank_mm);
        var nut=ReadBoltBearing(doc,request.nut,request.nut_mm,request.shank_mm);
        var axis=AssemblyBoltAxis(head,nut);
        var mesh=study.Mesh;
        var headImprint=BoltImprint(doc,mesh,head,request.head,positions);
        var nutImprint=BoltImprint(doc,mesh,nut,request.nut,positions);
        var results=study.Results;
        int count=results.GetMaximumAvailableSteps(), code;
        Require(count==1,"Expected one published static connector result step.");
        var data=Numbers(results.GetConnectorForces2(1,name,(int)swsUnit_e.swsUnitSI,out code));
        Check(code,"Read native bolt forces: "+name);
        Require(data.Length==16 && data.All(Finite),"Unexpected native bolt force and moment array.");
        var axial=data.Skip(4).Take(3).ToArray();
        var shear=data.Take(3).ToArray();
        double signedAxial=BoltDot(axial,axis);
        double axialRoundoff=2e-7*Math.Max(1,data[7]),shearRoundoff=2e-7*Math.Max(1,data[3]);
        Require(signedAxial>0 && Math.Abs(signedAxial-data[7])<=axialRoundoff &&
            Math.Abs(Norm(shear)-data[3])<=shearRoundoff && Math.Abs(BoltDot(shear,axis))<=shearRoundoff,
            "Reopened connector forces differ from the approved bolt axis and reported resultants: "+name);
        bool preloadOnly=!input.creation.HasExternalLoad;
        bool shearAccepted=input.creation.bolts.Length>1 || data[3]<=input.force_tolerance;
        Require(!preloadOnly || (Math.Abs(signedAxial-request.preload_N)<=input.force_tolerance && shearAccepted),
            "Preload-only bolt force differs from the approved axial preload or exceeds the single-bolt shear tolerance: "+name);
        return new {name,step=1,native_step_count=count,code,unit_system="SI",frame="assembly_global",
            cwr_sha256=digest,case_kind=preloadOnly ? "preload_only" : "working_load",
            anchor_basis="native bearing imprints on resolved CAD seats",head=headImprint,nut=nutImprint,
            axis_nut_to_head=axis,axial_N=axial,axial_signed_N=signedAxial,shear_N=shear,shear_resultant_N=data[3],data_raw=data};
    }
}
