using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static object[] ReadAssemblyPinLoads(ICWResults results, Dictionary<string,string[]> pins) {
        return pins.OrderBy(pin=>pin.Key,StringComparer.Ordinal).Select(pin=>{
            int code;
            var data=results.GetConnectorForces2(1,pin.Key,(int)swsUnit_e.swsUnitSI,out code);
            Check(code,"Read native pin loads: "+pin.Key);
            var raw=Numbers(data);
            const int width=16;
            Require((raw.Length==width || raw.Length==2*width) && raw.All(Finite),
                "Unexpected pin force and moment layout: "+pin.Key);
            var ends=Enumerable.Range(0,raw.Length/width).Select(index=>{
                int start=width*index;
                return new {native_index=index,shear_N=raw.Skip(start).Take(3).ToArray(),
                    axial_N=raw.Skip(start+4).Take(3).ToArray(),bending_Nm=raw.Skip(start+8).Take(3).ToArray(),
                    torque_Nm=raw.Skip(start+12).Take(3).ToArray()};
            }).ToArray();
            return (object)new {name=pin.Key,selected_instances=pin.Value,frame="model_global",unit_system="SI",code,ends,data_raw=raw};
        }).ToArray();
    }

    static Dictionary<int,int> AssemblyNodalOffsets(double[] data, int width) {
        return Enumerable.Range(0,data.Length/width).ToDictionary(index=>PositiveMeshIndex(data[width*index]),index=>width*index);
    }

    static object AssemblyRegionalPeak(IEnumerable<int> ids, Func<int,double> value, Dictionary<int,double[]> positions,
                                       bool maximum) {
        int node=ids.Aggregate((a,b)=>(maximum ? value(b)>value(a) : value(b)<value(a)) ? b : a);
        return new {node,value=value(node),xyz_m=positions[node]};
    }

    static object ReadAssemblyContactResult(IModelDoc2 doc, ICWStudy study, string directory, AssemblyStaticInputs input,
            string digest) {
        var pair=input.creation==null ? null : input.creation.contact;
        if (pair==null) return null;
        int[] types=pair.coefficient>0 ? new[]{0,1} : new[]{0};
        var sides=new[]{pair.source,pair.target};
        var codes=new int[2,types.Length];
        var vectors=new double[2][][];
        for (int i=0;i<sides.Length;i++) {
            var face=ResolveNewAssemblyFace(doc,sides[i]);
            vectors[i]=new double[types.Length][];
            for (int j=0;j<types.Length;j++) {
                int code;
                double[] values;
                try { values=Numbers(study.Results.GetContactForcesAndFriction(1,null,new object[]{face},types[j],AssemblySI,out code)); }
                catch (COMException error) { code=error.ErrorCode; values=new double[0]; }
                codes[i,j]=code;
                if (code==0 && values.Length==4 && values.All(Finite)) vectors[i][j]=values.Take(3).ToArray();
            }
        }
        var observations=Enumerable.Range(0,types.Length).Select(i=>{
            var a=vectors[0][i];
            var b=vectors[1][i];
            var residual=a!=null && b!=null ? a.Zip(b,(f,g)=>f+g).ToArray() : null;
            return new {type=types[i]==0 ? "normal" : "friction",source_N=a,target_N=b,residual_N=residual,
                source_code=codes[0,i],target_code=codes[1,i]};
        }).ToArray();
        var normal=observations[0];
        string activation=normal.residual_N==null ? "unavailable" :
            Math.Max(Norm(normal.source_N),Norm(normal.target_N))>input.force_tolerance ? "active" : "below_force_tolerance";
        var record=new {step=1,frame="assembly_global",source_instance=pair.source.instance,target_instance=pair.target.instance,
            friction_coefficient=pair.coefficient,activation,observations,binding=new {cwr_sha256=digest,
                source_face_id=pair.source.id,target_face_id=pair.target.id}};
        Write(Path.Combine(directory,"contact-result.json"),record);
        Require(observations.All(item=>item.residual_N!=null && Norm(item.residual_N)<=input.force_tolerance),
            "Missing local contact forces or contact action–reaction exceeds the approved tolerance.");
        return record;
    }

    static void ReadAssemblyRerunResults(IModelDoc2 doc, ICWStudy study, AssemblyStaticInputs input,
            Dictionary<string,ModalInstance> instances, AssemblyStaticDefinition definition, string directory, string digest) {
        Directory.CreateDirectory(directory);
        var mesh=study.Mesh;
        Require(mesh.Quality==(int)swsMeshQuality_e.swsMeshQualityHigh &&
            mesh.MeshState==(int)swsMeshState_e.swsMeshStateExistsAndCurrent && study.Results!=null,
            "Expected a current solved solid Tet10 mesh.");
        var coordinates=ReadTet10NodeTable(mesh);
        var positions=ArchiveShellRows(coordinates,4).ToDictionary(row=>PositiveMeshIndex(row[0]),row=>row.Skip(1).ToArray());
        var displacements=ReadSolidNodalDisplacementData(study);
        const int stressWidth=12, vonColumn=10;
        int code;
        var rawStress=study.Results.GetStress(0,1,null,
            (int)swsStrengthUnit_e.swsStrengthUnitNewtonPerSquareMillimeter,out code);
        Check(code,"Read nodal equivalent stress");
        var stresses=Numbers(rawStress);
        var reactions=ReadSolidNodalReactionData(study);

        ExportTet10Tables(mesh,coordinates,Path.Combine(directory,"nodes.csv"),Path.Combine(directory,"tet10.csv"));
        ExportTet10NodalField(Path.Combine(directory,"displacements.csv"),"id,ux_mm,uy_mm,uz_mm",positions,displacements,5,1,2,3);
        ExportTet10NodalField(Path.Combine(directory,"equivalent-stress.csv"),"id,von_MPa",positions,stresses,stressWidth,vonColumn);
        ExportTet10NodalField(Path.Combine(directory,"reactions.csv"),"id,fx_N,fy_N,fz_N,mx_N_m,my_N_m,mz_N_m",
            positions,reactions,9,1,2,3,5,6,7);
        var boundaries=AssemblyStaticBoundaries(study);
        var groups=AssemblyStaticFaceGroups(doc,study,boundaries,input.face_groups,instances,positions);
        Write(Path.Combine(directory,"face-node-groups.json"),new {nodes=mesh.NodeCount,elements=mesh.ElementCount,
            selection_node_sets=groups});

        var uOffsets=AssemblyNodalOffsets(displacements,5);
        var stressOffsets=AssemblyNodalOffsets(stresses,stressWidth);
        Func<int,double> von=id=>stresses[stressOffsets[id]+vonColumn];
        var nativeMax=ReadSolidStress(study,swsStressComponent_e.swsStressComponentVON);
        Require(stressOffsets.Keys.All(id=>von(id)>=0) && Close(nativeMax.value,stressOffsets.Keys.Max(von)),
            "Nodal stress column differs from the native equivalent-stress maximum.");
        var regions=groups.Select(group=>{
            var extrema=Enumerable.Range(1,3).Select(channel=>{
                Func<int,double> value=id=>displacements[uOffsets[id]+channel];
                return new {component="U"+"XYZ"[channel-1],minimum=AssemblyRegionalPeak(group.ids,value,positions,false),
                    maximum=AssemblyRegionalPeak(group.ids,value,positions,true)};
            }).ToArray();
            return new {group.item,group.selection_index,group.component,nodes=group.ids.Length,
                displacement_extrema_mm=extrema,von_nodal_max_MPa=AssemblyRegionalPeak(group.ids,von,positions,true)};
        }).ToArray();
        var supportSets=boundaries.Where(item=>item.State==0 && (item.Type==AssemblyFixtureType || item.Type==AssemblyElasticType))
            .OrderBy(item=>item.Name,StringComparer.Ordinal).Select(item=>{
                var reference=item.Type==AssemblyFixtureType &&
                    ((ICWRestraint)item).RestraintType==(int)swsRestraintType_e.swsRestraintTypeReferenceGeometry
                    ? item.GetReferenceGeometry(out code) : null;
                var faces=SavedBoundarySelections(item,reference).Where(entity=>reference==null || sw.IsSame(reference,entity)!=1).Cast<IFace2>();
                var nodes=faces.SelectMany(face=>Nodes(mesh,face)).ToArray();
                Require(nodes.Length>0 && nodes.All(node=>positions.ContainsKey(node.Key) &&
                    node.Value.Zip(positions[node.Key],Close).All(x=>x)),"A support does not match the global mesh: "+item.Name);
                var ids=nodes.Select(node=>node.Key).Distinct().OrderBy(id=>id).ToArray();
                var support=ids.ToDictionary(id=>id,id=>positions[id]);
                var wrench=SumSolidNodalWrench(reactions,support,ids,true);
                return new {name=item.Name,ids,wrench};
            }).ToArray();
        Require(supportSets.Length>0,"No active face-support reactions in the solved study.");
        var union=supportSets.SelectMany(support=>support.ids).Distinct().OrderBy(id=>id).ToArray();
        var supportPositions=union.ToDictionary(id=>id,id=>positions[id]);
        var supportUnion=SumSolidNodalWrench(reactions,supportPositions,union,true);
        var applied=definition.applied;
        var forceResidual=applied.force_N.Zip(supportUnion.force_N,(a,b)=>a+b).ToArray();
        var momentResidual=applied.moment_about_global_origin_Nm.Zip(supportUnion.moment_about_global_origin_Nm,(a,b)=>a+b).ToArray();
        var tables=new[]{"nodes.csv","tet10.csv","displacements.csv","equivalent-stress.csv","reactions.csv","face-node-groups.json"}
            .ToDictionary(name=>name,name=>Hash(Path.Combine(directory,name)));
        var result=new {study=study.Name,configuration=study.ConfigurationName,cwr_sha256=digest,
            result_step=1,frame="model_global",nodes=mesh.NodeCount,elements=mesh.ElementCount,
            ures_max_mm=AssemblyRegionalPeak(positions.Keys.OrderBy(id=>id),
                id=>Norm(new[]{displacements[uOffsets[id]+1],displacements[uOffsets[id]+2],displacements[uOffsets[id]+3]}),positions,true),
            von_nodal_max_MPa=nativeMax,regions,tables,connector_loads=ReadAssemblyPinLoads(study.Results,definition.pins),
            support_reactions=supportSets.Select(s=>new {s.name,nodes=s.ids.Length,s.wrench}).ToArray(),
            balance=new {applied,support_union=supportUnion,force_residual_N=forceResidual,moment_residual_Nm=momentResidual,
                force_residual_norm_N=Norm(forceResidual),moment_residual_norm_Nm=Norm(momentResidual),
                force_tolerance_N=input.force_tolerance,moment_tolerance_Nm=input.moment_tolerance}};
        var path=Path.Combine(directory,"result.json");
        var contactResult=ReadAssemblyContactResult(doc,study,directory,input,digest);
        if (contactResult==null && definition.bolt_names.Length==0) Write(path,result);
        else {
            var report=ObjectAt(Json.DeserializeObject(Json.Serialize(result)),"assembly result");
            if (contactResult!=null) report.Add("local_contact",contactResult);
            if (definition.bolt_names.Length>0) {
                Require(definition.bolt_names.All(name=>!string.IsNullOrWhiteSpace(name)),"A saved native bolt is missing.");
                var bolts=definition.bolt_names.Select((name,index)=>
                    ReadAssemblyBoltResults(doc,study,input,input.creation.bolts[index],name,positions,digest)).ToArray();
                if (bolts.Length==1) {
                    Write(Path.Combine(directory,"bolt-result.json"),bolts[0]);
                    report.Add("bolt",bolts[0]);
                } else {
                    Write(Path.Combine(directory,"bolt-results.json"),new {bolts});
                    report.Add("bolts",bolts);
                }
            }
            Write(path,report);
        }
    }
}
