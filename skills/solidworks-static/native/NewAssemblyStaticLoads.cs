using System;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    const int AssemblyElasticType = ModalElasticSupportType;
    const int AssemblyPressureType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypePressure;
    const int AssemblyRemoteType = (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRemoteLoad;
    const int PressurePascals = (int)swsPressureUnit_e.swsPressureUnit_NewtonsPerMeterSquared;
    const int DisplacementMillimetres = (int)swsLinearUnit_e.swsLinearUnitMillimeters;
    const int AssemblySI = (int)swsUnit_e.swsUnitSI;

    static void AddNewAssemblyBoundaries(IModelDoc2 doc, ICWStudy study, NewAssemblyStaticInputs input) {
        var manager=study.LoadsAndRestraintsManager;
        var basis=GlobalXY(doc);
        if (input.fixed_faces.Length>0)
            AddFaceForceSupport(manager,input.fixed_faces.Select(face=>ResolveNewAssemblyFace(doc,face)).ToArray());
        foreach (var item in input.prescribed) {
            var dofs=item.translation_mm;
            object[] values=dofs.Select(v=>(object)v.GetValueOrDefault()).Concat(dofs.Select(v=>(object)(v.HasValue ? 1 : 0))).ToArray();
            int code;
            manager.AddPrescribedDisplacement(values,DisplacementMillimetres,new object[]{ResolveNewAssemblyFace(doc,item.face)},basis,out code);
            Check(code,"Add prescribed face displacement");
        }
        foreach (var item in input.elastic) {
            int code=0;
            var face=ResolveNewAssemblyFace(doc,item.face);
            Require(face.IGetSurface().IsPlane(),"Elastic support requires one planar face.");
            var elastic=manager.AddElasticConnector(new object[]{face},ref code);
            Check(code,"Add elastic support");
            elastic.ElasticConnectorBeginEdit();
            elastic.Unit=AssemblySI;
            elastic.StiffnessType=(int)swsStiffnessType_e.swsStiffnessTypeTotal;
            elastic.NormalStiffnessValue=item.normal_N_m;
            elastic.ShearStiffnessValue=item.shear_N_m;
            Check(elastic.ElasticConnectorEndEdit(),"Commit elastic support in N/m");
        }
        foreach (var item in input.face_forces)
            AddVectorFaceForce(manager,basis,ResolveNewAssemblyFace(doc,item.Item1),item.Item2);
        foreach (var item in input.pressures) {
            int code;
            var face=ResolveNewAssemblyFace(doc,item.Item1);
            Require(face.IGetSurface().IsPlane(),"The pressure balance requires a planar selected face.");
            var pressure=manager.AddPressure((int)swsPressureType_e.swsPressureTypeNormal,new object[]{face},null,out code);
            Check(code,"Add uniform normal pressure");
            pressure.PressureBeginEdit();
            pressure.Unit=PressurePascals;
            pressure.Value=Math.Abs(item.Item2);
            pressure.IncludeNonUniformDistribution2=false;
            pressure.ReverseDirection2=item.Item2<0;
            Check(pressure.PressureEndEdit(),"Commit uniform pressure in Pa");
        }
        if (input.gravity!=null) {
            int code;
            var gravity=manager.AddGravity(basis,out code);
            Check(code,"Add assembly gravity");
            gravity.GravityBeginEdit();
            gravity.Unit=AssemblySI;
            gravity.SetGravitationalAcclerationValues(input.gravity[0],input.gravity[1],input.gravity[2]);
            Check(gravity.GravityEndEdit(),"Commit gravity in m/s²");
        }
        foreach (var item in input.remote) {
            int code;
            var load=manager.AddRemoteLoad((int)swsRemoteLoadType_e.swsRemoteLoadType_DirectLoad,
                new object[]{ResolveNewAssemblyFace(doc,item.face)},MeshMetres,item.location_m[0],item.location_m[1],item.location_m[2],out code);
            Check(code,"Add direct remote load");
            load.RemoteLoadBeginEdit();
            load.SetReferenceCoordinateSystem2(true,null);
            load.LocationUnit=MeshMetres;
            load.ForceOrTranslationUnit=(int)swsForceUnit_e.swsForceUnitNOrNm;
            load.MomentOrRotationUnit=(int)swsForceUnit_e.swsForceUnitNOrNm;
            var f=item.force_N;
            var m=item.moment_Nm;
            load.SetForceOrTranslationValues2(f.Any(v=>v!=0),f[0]!=0,f[0],f[1]!=0,f[1],f[2]!=0,f[2]);
            load.SetMomentOrRotationValues2(m.Any(v=>v!=0),m[0]!=0,m[0],m[1]!=0,m[1],m[2]!=0,m[2]);
            Check(load.RemoteLoadEndEdit(),"Commit remote load and couple");
        }
    }

    static object ReadAssemblyPrescribedDisplacement(IModelDoc2 doc, ICWRestraint restraint, object reference) {
        Require(reference!=null && sw.IsSame(reference,GlobalXY(doc))==1 && restraint.Unit==DisplacementMillimetres,
            "Expected a prescribed displacement in mm in global XYZ.");
        bool tx,ty,tz,rx,ry,rz,rtx,rty,rtz,rrx,rry,rrz;
        double x,y,z,ax,ay,az;
        restraint.GetTranslationComponentsValues2(out tx,out ty,out tz,out x,out y,out z);
        restraint.GetRotationComponentsValues2(out rx,out ry,out rz,out ax,out ay,out az);
        restraint.GetReverseDirections2(out rtx,out rty,out rtz,out rrx,out rry,out rrz);
        Require((tx || ty || tz) && !rx && !ry && !rz && new[]{x,y,z}.All(Finite),"Unexpected prescribed displacement DOFs.");
        double?[] translation={tx ? (double?)(rtx ? -Math.Abs(x) : x) : null,
            ty ? (double?)(rty ? -Math.Abs(y) : y) : null,tz ? (double?)(rtz ? -Math.Abs(z) : z) : null};
        return new {kind="prescribed_displacement",unit_code=restraint.Unit,
            coordinate_type=restraint.GetCoordinateType(),translation_mm=translation,
            translation_enabled=new[]{tx,ty,tz},reverse_translation=new[]{rtx,rty,rtz},rotation_enabled=new[]{rx,ry,rz}};
    }

    static object AssemblyPressureWrench(SavedPressure pressure, object reference, object[] selections, SolidNodalWrench applied) {
        var face=selections.Length==1 ? selections[0] as IFace2 : null;
        Require(reference==null && face!=null && face.IGetSurface().IsPlane() &&
            pressure.pressure_type_code==(int)swsPressureType_e.swsPressureTypeNormal && pressure.unit_code==PressurePascals &&
            !pressure.nonuniform && Finite(pressure.value) && pressure.value>0,"Expected an SI uniform normal planar-face pressure.");
        var owner=AssemblyEntityOwner(face);
        var point=AssemblyGlobalVector(TrimmedFaceCentroid(face,true).Select(v=>v/1000).ToArray(),owner,true);
        var normal=AssemblyGlobalVector(Numbers(face.Normal),owner,false);
        var force=normal.Select(v=>v*face.GetArea()*pressure.value*(pressure.reverse_direction ? 1 : -1)).ToArray();
        var moment=BendingCross(point,force);
        AddAssemblyWrench(applied,force,moment);
        return new {point_m=point,force_N=force,moment_about_global_origin_Nm=moment};
    }

    static object ReadAssemblyRemoteForce(ICWRemoteLoad load, SolidNodalWrench applied) {
        bool global;
        load.GetReferenceCoordinateSystem2(out global);
        Require(global && load.LoadType==(int)swsRemoteLoadType_e.swsRemoteLoadType_DirectLoad &&
            load.LocationUnit==MeshMetres && load.ForceOrTranslationUnit==(int)swsForceUnit_e.swsForceUnitNOrNm &&
            load.MomentOrRotationUnit==(int)swsForceUnit_e.swsForceUnitNOrNm,"Expected a global direct remote force in SI units.");
        double x,y,z,fx,fy,fz,mx,my,mz;
        bool forces,moments,fxOn,fyOn,fzOn,mxOn,myOn,mzOn;
        load.GetLocationValues(out x,out y,out z);
        load.GetForceOrTranslationValues2(out forces,out fxOn,out fx,out fyOn,out fy,out fzOn,out fz);
        load.GetMomentOrRotationValues2(out moments,out mxOn,out mx,out myOn,out my,out mzOn,out mz);
        var point=new[]{x,y,z};
        var force=new[]{forces && fxOn ? fx : 0,forces && fyOn ? fy : 0,forces && fzOn ? fz : 0};
        var couple=new[]{moments && mxOn ? mx : 0,moments && myOn ? my : 0,moments && mzOn ? mz : 0};
        Require(point.All(Finite),"Invalid remote load location.");
        var moment=BendingCross(point,force).Zip(couple,(a,b)=>a+b).ToArray();
        AddAssemblyWrench(applied,force,moment);
        return new {kind="remote_force",global,load.LoadType,load.LocationUnit,load.ForceOrTranslationUnit,
            load.MomentOrRotationUnit,location_m=point,force_N=force,moment_Nm=couple,moment_about_global_origin_Nm=moment};
    }
}
