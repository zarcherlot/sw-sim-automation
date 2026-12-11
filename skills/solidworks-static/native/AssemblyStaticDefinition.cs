using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    const int AssemblyPinType = 34; // ICWPinConnector in the native loads and restraints manager.
    const int AssemblyFixtureType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint;
    const int AssemblyForceType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce;
    const int AssemblyGravityType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeGravity;
    const double NewtonsPerPound = 4.4482216152605;

    sealed class AssemblyDefinitionReadback {
        public object definition;
        public Dictionary<string,string> selection_ids = new Dictionary<string,string>(StringComparer.Ordinal);
    }

    sealed class AssemblyStaticDefinition {
        public AssemblyDefinitionReadback record;
        public SolidNodalWrench applied = new SolidNodalWrench();
        public Dictionary<string,ModalInstance> instances;
        public Dictionary<string,string[]> pins = new Dictionary<string,string[]>(StringComparer.Ordinal);
        public string[] bolt_names;
    }

    static double[] AssemblyGlobalVector(double[] value, IComponent2 component, bool point) {
        Require(value.Length==3 && value.All(Finite),"Invalid selection coordinates.");
        if (component==null) return value;
        var math=(IMathUtility)sw.GetMathUtility();
        var transform=component.Transform2;
        return point ? Numbers(((IMathPoint)math.CreatePoint(value)).IMultiplyTransform(transform).ArrayData)
                     : Numbers(((IMathVector)math.CreateVector(value)).IMultiplyTransform(transform).ArrayData);
    }

    static IComponent2 AssemblyEntityOwner(object entity) {
        var selected=entity as IEntity;
        return selected==null ? null : selected.IGetComponent2();
    }

    static double[] StraightEdgeMidpoint(IEdge edge) {
        Require(edge.IGetCurve().IsLine(),"Expected a straight force edge.");
        var start=edge.GetStartVertex() as IVertex;
        var end=edge.GetEndVertex() as IVertex;
        Require(start!=null && end!=null,"The force edge has no end vertices.");
        return Numbers(start.GetPoint()).Zip(Numbers(end.GetPoint()),(a,b)=>(a+b)/2).ToArray();
    }

    static object AssemblyDefinitionSelection(IModelDoc2 doc, object entity, int code, string key,
                                               AssemblyDefinitionReadback readback, Dictionary<string,object> approvedIds) {
        var owner=AssemblyEntityOwner(entity);
        var id=doc.Extension.GetPersistReference3(entity) as byte[];
        Require(id!=null && id.Length>0,"Cannot persist the saved selection: "+key);
        readback.selection_ids.Add(key,Convert.ToBase64String(id));
        if (approvedIds!=null) {
            var approved=DecodeCadId(TextField(approvedIds,key));
            if (doc.Extension.IsSamePersistentID(approved,id)!=1) {
                int status;
                var original=doc.Extension.GetObjectByPersistReference3(approved,out status);
                Require(status==0 && original!=null && sw.IsSame(original,entity)==1 &&
                    AssemblyEntityInstance(original)==AssemblyEntityInstance(entity),"Saved selection identity differs: "+key);
            }
        }
        var edge=entity as IEdge;
        if (edge!=null) {
            var start=edge.GetStartVertex() as IVertex;
            var end=edge.GetEndVertex() as IVertex;
            return new {kind="edge",selection_code=code,instance=owner==null ? null : owner.Name2,
                start_m=start==null ? null : Numbers(start.GetPoint()),end_m=end==null ? null : Numbers(end.GetPoint())};
        }
        var vertex=entity as IVertex;
        if (vertex!=null)
            return new {kind="vertex",selection_code=code,instance=owner==null ? null : owner.Name2,point_m=Numbers(vertex.GetPoint())};
        var data=ObjectAt(Json.DeserializeObject(Json.Serialize(ModalAssemblySelection(doc,entity,code))),key);
        data.Remove("persist");
        var face=entity as IFace2;
        if (face!=null && face.IGetSurface().IsCylinder())
            data.Add("cylinder_raw_m",Numbers(face.IGetSurface().CylinderParams));
        return data;
    }

    static object AssemblyAppliedForce(IModelDoc2 doc, ICWLoadsAndRestraints boundary, object reference, object[] selections,
                                       SolidNodalWrench applied) {
        var force=(ICWForce)boundary;
        Require(!force.IncludeNonUniformDistribution2 && selections.Length==1,
            "Balance requires a uniform load on one face, straight edge or vertex: "+boundary.Name);
        var entity=selections[0];
        var owner=AssemblyEntityOwner(entity);
        Require(owner!=null,"The force selection has no part instance: "+boundary.Name);
        var face=entity as IFace2;
        var edge=entity as IEdge;
        var vertex=entity as IVertex;
        double[] point;
        if (face!=null) point=TrimmedFaceCentroid(face,face.IGetSurface().IsPlane()).Select(x=>x/1000).ToArray();
        else if (edge!=null) point=StraightEdgeMidpoint(edge);
        else {
            Require(vertex!=null,"Unsupported force selection: "+boundary.Name);
            point=Numbers(vertex.GetPoint());
        }
        point=AssemblyGlobalVector(point,owner,true);
        double forceFactor, lengthFactor;
        switch ((swsForceUnit_e)force.Unit) {
            case swsForceUnit_e.swsForceUnitNOrNm: forceFactor=1; lengthFactor=1; break;
            case swsForceUnit_e.swsForceUnitlbOrlbin: forceFactor=NewtonsPerPound; lengthFactor=0.0254; break;
            case swsForceUnit_e.swsForceUnitkgfOrkgfcm: forceFactor=9.80665; lengthFactor=0.01; break;
            default: throw new InvalidDataException("Unsupported force unit on "+boundary.Name);
        }
        double[] vector, couple=new double[3];
        if (force.ForceType==(int)swsForceType_e.swsForceTypeNormal) {
            Require(face!=null && face.IGetSurface().IsPlane(),"Expected a planar normal force on "+boundary.Name);
            var local=PlanarNormalResultant(force.NormalForceOrTorqueValue,Numbers(face.Normal),Numbers(boundary.GetDirection()));
            Require(local!=null,"Invalid normal force on "+boundary.Name);
            vector=AssemblyGlobalVector(local,owner,false).Select(v=>v*forceFactor).ToArray();
        } else {
            Require(force.ForceType==(int)swsForceType_e.swsForceTypeForceOrMoment && reference!=null &&
                sw.IsSame(reference,GlobalXY(doc))==1,"Expected force components in the global XY reference plane: "+boundary.Name);
            bool fx, fy, fz, mx, my, mz;
            double x, y, z, a, b, c;
            force.GetForceComponentValues2(out fx,out fy,out fz,out x,out y,out z);
            force.GetMomentComponentValues2(out mx,out my,out mz,out a,out b,out c);
            vector=new[]{fx ? x*forceFactor : 0,fy ? y*forceFactor : 0,fz ? z*forceFactor : 0};
            couple=new[]{mx ? a*forceFactor*lengthFactor : 0,my ? b*forceFactor*lengthFactor : 0,mz ? c*forceFactor*lengthFactor : 0};
        }
        var moment=BendingCross(point,vector).Zip(couple,(a,b)=>a+b).ToArray();
        AddAssemblyWrench(applied,vector,moment);
        return new {point_m=point,force_N=vector,couple_Nm=couple,moment_about_global_origin_Nm=moment};
    }

    static void AddAssemblyWrench(SolidNodalWrench wrench, double[] force, double[] moment) {
        Require(force.All(Finite) && moment.All(Finite),"Nonfinite assembly force or moment.");
        for (int axis=0;axis<3;axis++) {
            wrench.force_N[axis]+=force[axis];
            wrench.moment_about_global_origin_Nm[axis]+=moment[axis];
        }
    }

    static object[] AssemblyMaterials(ICWStudy study, Dictionary<string,IBody2[]> bodies,
                                      Dictionary<string,double> densities) {
        var rows=new List<object>();
        var solids=study.SolidManager;
        var seen=new HashSet<string>(StringComparer.Ordinal);
        for (int i=0;i<solids.ComponentCount;i++) {
            int code;
            var component=solids.GetComponentAt(i,out code);
            Check(code,"Read assembly study component");
            if (component.SolidBodyCount==0) continue;
            string name=component.ComponentName;
            Require(bodies.ContainsKey(name) && seen.Add(name) && bodies[name].Length==component.SolidBodyCount,
                "Simulation solid inventory differs from the resolved CAD instance: "+name);
            for (int j=0;j<component.SolidBodyCount;j++) {
                var body=component.GetSolidBodyAt(j,out code);
                Check(code,"Read assembly study solid");
                var material=body.GetSolidBodyMaterial();
                Require(material!=null && material.ModelType==(int)swsMaterialModelType_e.swsMaterialModelTypeLinearElasticIsotropic,
                    "Expected a linear isotropic material on "+name+"/"+body.SolidBodyName);
                bool youngCurve, poissonCurve, densityCurve;
                double young=material.GetPropertyByName2(0,"EX",out youngCurve);
                double poisson=material.GetPropertyByName2(0,"NUXY",out poissonCurve);
                double density=material.GetPropertyByName2(0,"DENS",out densityCurve);
                Require(!youngCurve && !poissonCurve && !densityCurve && Finite(young) && young>0 &&
                    Finite(poisson) && poisson>-1 && poisson<0.5 && Finite(density) && density>=0,
                    "Invalid or temperature-dependent elastic properties on "+name+"/"+body.SolidBodyName);
                if (component.SolidBodyCount==1) densities.Add(name,density);
                rows.Add(new {instance=name,body=body.SolidBodyName,material=ModalMaterial(material),source=material.Source});
            }
        }
        Require(seen.SetEquals(bodies.Keys),"Missing study solids or materials for one or more active part instances.");
        return rows.ToArray();
    }

    static object[] AssemblyGravityWrenches(IModelDoc2 doc, ICWLoadsAndRestraints boundary, object reference, object[] selections,
            IComponent2[] parts, Dictionary<string,IBody2[]> bodies, Dictionary<string,double> densities, SolidNodalWrench applied) {
        var gravity=(ICWGravity)boundary;
        Require(gravity.Unit==(int)swsUnit_e.swsUnitSI && reference!=null && sw.IsSame(reference,GlobalXY(doc))==1 &&
            selections.Length==0,"Expected whole-assembly SI gravity in the global XY basis: "+boundary.Name);
        var acceleration=SavedGravityAcceleration(gravity);
        return parts.Select(part=>{
            double density;
            Require(densities.TryGetValue(part.Name2,out density) && density>0,
                "Gravity balance requires one solid with positive study density per participating instance: "+part.Name2);
            var props=Numbers(bodies[part.Name2][0].GetMassProperties(density));
            Require(props.Length>=6 && props.Take(6).All(Finite) && props[3]>0 && Close(props[5],props[3]*density),
                "Invalid mass properties for "+part.Name2);
            double mass=props[5];
            var center=AssemblyGlobalVector(props.Take(3).ToArray(),part,true);
            var force=acceleration.Select(a=>a*mass).ToArray();
            var moment=BendingCross(center,force);
            AddAssemblyWrench(applied,force,moment);
            return (object)new {instance=part.Name2,volume_m3=props[3],density_kg_m3=density,mass_kg=mass,center_m=center,
                acceleration_m_s2=acceleration,force_N=force,moment_about_global_origin_Nm=moment};
        }).ToArray();
    }

    static object AssemblyPinParameters(ICWPinConnector pin) {
        Require(!pin.IncludeMass && !pin.IncludeStrengthData,"Expected a pin without added mass or strength check.");
        int unit=pin.Unit;
        double stiffness=pin.RotationalStiffnessValue, axial=pin.AxialStiffnessValue;
        Require(Finite(stiffness) && stiffness>=0 && Finite(axial) && axial>=0,"Invalid saved pin stiffness.");
        double? torqueUnit=unit==(int)swsUnit_e.swsUnitSI ? 1.0 :
            unit==(int)swsUnit_e.swsUnitEnglish ? (double?)(NewtonsPerPound*0.0254) : null;
        return new {kind="pin",unit,rotation_stiffness_raw=stiffness,rotation_stiffness_Nm_per_rad=stiffness*torqueUnit,
            axial_stiffness_raw=axial,with_key=pin.IncludeTypeWithKey,with_retainer=pin.IncludeTypeWithRetainerRing,
            distributed=pin.AllowDistributedCoupling2};
    }

    static object AssemblyContactDefinition(IModelDoc2 doc, ICWStudy study,
            AssemblyDefinitionReadback record, Dictionary<string,object> approvedIds, bool allowSurfaceContact) {
        var contact=study.ContactManager;
        int globalType, globalOption;
        contact.GetGlobalContact(out globalType,out globalOption);
        Require(globalType==(int)swsContactType_e.swsContactTypeBonded || globalType==(int)swsContactType_e.swsContactTypeFreeOrInsulated,
            "Expected bonded or free assembly contact.");
        var sets=Enumerable.Range(0,contact.ContactSetCount).Select(i=>{
            var set=contact.GetContactSetAt(i);
            bool surfaceContact=set.ContactSetType==LocalAssemblyNoPenetration && allowSurfaceContact;
            Require(set.State!=0 || set.ContactSetType==LocalAssemblyBonded || set.ContactSetType==LocalAssemblyFree || surfaceContact,
                "Unsupported active local contact: "+set.ContactName);
            var source=Enumerable.Range(0,set.SourceEntityCount).Select(j=>{
                int code;
                return AssemblyDefinitionSelection(doc,set.GetSourceEntityAt(j,out code),code,
                    "contacts/"+i+"/source/"+j,record,approvedIds);
            }).ToArray();
            var target=Enumerable.Range(0,set.TargetEntityCount).Select(j=>{
                int code;
                return AssemblyDefinitionSelection(doc,set.GetTargetEntityAt(j,out code),code,
                    "contacts/"+i+"/target/"+j,record,approvedIds);
            }).ToArray();
            if (!surfaceContact || set.State!=0) return (object)new {set.ContactName,set.ContactSetType,set.State,set.Options,source,target};
            return new {set.ContactName,set.ContactSetType,set.State,set.Options,source,target,
                friction=set.IncludeFriction2,friction_coefficient=set.IncludeFriction2 ? set.FrictionValue : 0,
                gap_type=set.GapType,clearance_value=set.ClearanceValue,clearance_unit=set.ClearanceUnit};
        }).ToArray();
        var components=Enumerable.Range(0,contact.ContactComponentCount).Select(i=>{
            var row=contact.GetContactComponentAt(i);
            Require(row.GlobalContact2 || row.ContactName=="Global Contact" || row.State!=0,
                "Component-level contact assignment is outside the verified definition scope: "+row.ContactName);
            int type=row.ContactComponentType;
            Require(row.State!=0 || type==(int)swsContactType_e.swsContactTypeBonded ||
                type==(int)swsContactType_e.swsContactTypeFreeOrInsulated,"Unsupported active component contact: "+row.ContactName);
            bool friction=row.IncludeFriction2, clearance=row.IncludeClearance2;
            var flags=new {row.ContactName,row.State,row.GlobalContact2,row.ContactComponentType,row.Option,friction,clearance};
            if (!friction && !clearance) return (object)flags;
            // Bonded/free interactions can store these settings even without an active frictional contact law.
            return new {flags,friction_value=friction ? (double?)row.FrictionValue : null,
                clearance_value=clearance ? (double?)row.ClearanceValue : null,
                clearance_unit=clearance ? (int?)row.ClearanceUnit : null};
        }).ToArray();
        return new {global_type=globalType,global_option=globalOption,sets,components};
    }

    static AssemblyStaticDefinition ReadAssemblyStaticDefinition(IModelDoc2 doc, ICWStudy study,
            AssemblyStaticInputs input, Dictionary<string,string> files, Dictionary<string,object> approved) {
        var options=study.StaticStudyOptions;
        bool localContact=input.creation!=null && input.creation.contact!=null;
        if (localContact)
            Require(!options.IncludeGlobalFriction2 && !options.IgnoreClearanceForSurfaceContact2,
                "Expected local friction and clearance semantics on the no-penetration pair.");
        var settings=new {options.SolverType,options.LargeDisplacement2,options.UseSoftSpring2,options.UseInertialRelief2,
            options.UseInPlaneEffect2,options.AdaptiveMethodType,options.IncompatibleBondingOption,options.ThermalResults,
            options.CheckFlowPressure2};
        Require(!settings.LargeDisplacement2 && !settings.UseSoftSpring2 && !settings.UseInertialRelief2 &&
            !settings.UseInPlaneEffect2 && settings.AdaptiveMethodType==0 && settings.ThermalResults==0 && !settings.CheckFlowPressure2 &&
            study.Mesh.Quality==(int)swsMeshQuality_e.swsMeshQualityHigh,
            "Expected saved small-displacement, high-quality pure solid statics without artificial support or imported fields.");
        var components=ActiveAssemblyComponents(doc);
        var instances=ModalAssemblyInstances(doc,files,input.instances,components);
        var parts=components.Where(part=>AssemblyFileType(part.GetPathName(),".sldprt")).ToArray();
        var bodies=parts.ToDictionary(part=>part.Name2,part=>{
            object info;
            var solid=part.GetBodies3((int)swBodyType_e.swSolidBody,out info) as Array;
            var sheets=part.GetBodies3((int)swBodyType_e.swSheetBody,out info) as Array;
            Require(solid!=null && solid.Length>0 && (sheets==null || sheets.Length==0),"Expected pure solid CAD: "+part.Name2);
            return solid.Cast<IBody2>().ToArray();
        },StringComparer.Ordinal);
        var density=new Dictionary<string,double>(StringComparer.Ordinal);
        var materials=AssemblyMaterials(study,bodies,density);
        var record=new AssemblyDefinitionReadback();
        var readback=new AssemblyStaticDefinition {record=record,instances=instances,
            bolt_names=new string[input.creation==null ? 0 : input.creation.bolts.Length]};
        var ids=approved==null ? null : ObjectAt(approved["selection_ids"],"source selection IDs");
        var contacts=AssemblyContactDefinition(doc,study,record,ids,localContact);
        var boundaries=AssemblyStaticBoundaries(study);
        var rows=boundaries.Select((item,index)=>{
            string name=item.Name;
            int type=item.Type, state=item.State;
            if (state!=0) return (object)new {name,type,state};
            string prefix="boundary/"+index;
            if (type==AssemblyBoltType && readback.bolt_names.Length>0)
                return ReadAssemblyBoltDefinition(doc,item,input.creation,readback,ids,prefix);
            bool supported=type==AssemblyFixtureType || type==AssemblyForceType || type==AssemblyGravityType || type==AssemblyPinType ||
                input.creation!=null && (type==AssemblyPressureType || type==AssemblyElasticType || type==AssemblyRemoteType);
            Require(supported,"Unsupported active assembly boundary: "+name+" (type "+type+")");
            int refCode=0;
            object reference=type==AssemblyPinType || type==AssemblyPressureType || type==AssemblyElasticType || type==AssemblyRemoteType
                ? null : item.GetReferenceGeometry(out refCode);
            var entities=SavedBoundarySelections(item,reference);
            var selections=entities.Where(entity=>reference==null || sw.IsSame(entity,reference)!=1).ToArray();
            var selected=selections.Select((entity,slot)=>AssemblyDefinitionSelection(doc,entity,0,prefix+"/"+slot,record,ids)).ToArray();
            var basis=reference==null ? null : AssemblyDefinitionSelection(doc,reference,refCode,prefix+"/reference",record,ids);
            object wrench=null, parameters;
            if (type==AssemblyPinType) {
                var owners=selections.Select(AssemblyEntityInstance).ToArray();
                Require(owners.Length==2 && owners.All(o=>o!=null && bodies.ContainsKey(o)) && owners[0]!=owners[1] &&
                    selections.All(e=>e is IFace2 && ((IFace2)e).IGetSurface().IsCylinder()),
                    "Expected two cylindrical pin selections on distinct approved instances: "+name);
                readback.pins.Add(name,owners);
                parameters=AssemblyPinParameters((ICWPinConnector)item);
            } else if (type==AssemblyRemoteType) {
                Require(selections.Length==1 && selections[0] is IFace2,"Expected one selected face for the remote force.");
                parameters=wrench=ReadAssemblyRemoteForce((ICWRemoteLoad)item,readback.applied);
            } else {
                parameters=SavedBoundaryParameters(doc,item);
                if (type==AssemblyFixtureType) {
                    var fixture=(ICWRestraint)item;
                    int restraint=fixture.RestraintType;
                    bool prescribed=input.creation!=null && restraint==(int)swsRestraintType_e.swsRestraintTypeReferenceGeometry;
                    Require((restraint==(int)swsRestraintType_e.swsRestraintTypeFixed || prescribed) &&
                        selections.Length>0 && selections.All(s=>s is IFace2 && bodies.ContainsKey(AssemblyEntityInstance(s) ?? "")),
                        "Expected a fixed or approved prescribed face fixture: "+name);
                    if (prescribed) parameters=ReadAssemblyPrescribedDisplacement(doc,fixture,reference);
                } else if (type==AssemblyGravityType) {
                    wrench=AssemblyGravityWrenches(doc,item,reference,selections,parts,bodies,density,readback.applied);
                } else if (type==AssemblyPressureType) {
                    wrench=AssemblyPressureWrench((SavedPressure)parameters,reference,selections,readback.applied);
                } else if (type==AssemblyElasticType) {
                    Require(selections.Length==1 && selections[0] is IFace2 && ((IFace2)selections[0]).IGetSurface().IsPlane(),
                        "Expected a single planar elastic support: "+name);
                } else {
                    wrench=AssemblyAppliedForce(doc,item,reference,selections,readback.applied);
                }
            }
            return new {name,type,state,selected,basis,parameters,wrench};
        }).ToArray();
        Require(input.creation!=null || (boundaries.Any(b=>b.State==0 && b.Type==AssemblyFixtureType) &&
            boundaries.Any(b=>b.State==0 && (b.Type==AssemblyForceType || b.Type==AssemblyGravityType))),
            "Assembly equilibrium requires fixed supports and an independently measurable applied load.");
        record.definition=new {study=study.Name,configuration=study.ConfigurationName,study.AnalysisType,study.MeshType,
            component_instances=instances,settings,materials,contacts,boundaries=rows};
        if (approved!=null) {
            Require(record.selection_ids.Count==ids.Count,"Selected entity count differs from the approved study.");
            Require(SameJson(Json.DeserializeObject(Json.Serialize(record.definition)),approved["definition"]),
                "Work copy material, load, fixture or connection definition differs from the source study.");
        }
        return readback;
    }
}
