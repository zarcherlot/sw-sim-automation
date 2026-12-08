using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    const int DropKind = (int)swsAnalysisStudyType_e.swsAnalysisStudyTypeDropTest;

    static object DropMaterial(ICWMaterial material) {
        Require(material!=null,"Missing material of an active drop-test body.");
        var properties=new Dictionary<string,object>();
        foreach (var key in new[]{"EX","NUXY","DENS","SIGYLD","ETAN"}) {
            bool curve;
            double value=material.GetPropertyByName2((int)swsUnitSystem_e.swsUnitSystemSI,key,out curve);
            properties[key]=new {value=Finite(value) ? (double?)value : null,temperature_curve=curve};
        }
        object stressStrain = new { status="not_requested_for_elastic_material" };
        if (material.ModelType!=0) {
            try {
                var array=material.GetStressStrainCurve() as Array;
                stressStrain=new { status=array!=null && array.Length>0 ? "available" : "unavailable", raw=array };
            } catch (COMException error) {
                stressStrain=new { status="read_failed", code=error.ErrorCode };
            }
        }
        return new {material.MaterialName,material.ModelType,material.MaterialUnits,properties_SI=properties,
                    stress_strain_curve=stressStrain};
    }

    static object SavedDropDefinition(ICWStudy study, string sourceDigest, Dictionary<string,object> evidence,
                                      object evidenceFile) {
        var options=study.DropTestStudyOptions;
        var result=study.DropTestResultOptions;
        var setup=study.DropTestSetup;
        Require(options!=null && result!=null && setup!=null,"The saved drop study has no complete setup.");
        object impact;
        int dropType, targetOrientation;
        bool flipGravity, flipVelocity;
        setup.DropTestSetupBeginEdit();
        try {
            dropType=setup.DropType; targetOrientation=setup.TargetOrientationType;
            flipGravity=setup.FlipGravityDirection2; flipVelocity=setup.FlipVelocityDirection2;
            impact=new {source="ICWDropTestSetup",DropType=dropType,setup.DropHeightType,setup.DropHeight,setup.DropHeightUnit,
                setup.Velocity,setup.VelocityUnit,FlipVelocityDirection2=flipVelocity,setup.Gravity,setup.GravityUnit,
                FlipGravityDirection2=flipGravity,TargetOrientationType=targetOrientation,setup.TargetStiffnessType,setup.FrictionCoefficient,
                setup.StiffnessUnit,setup.NormalStiffness,setup.TangentialStiffness,setup.MassDensity,
                setup.TargetThickness,setup.ThicknessUnit,setup.CriticalDampingRatio};
        } finally { Check(setup.DropTestSetupEndEdit(),"Read saved drop setup"); }
        bool velocityAtImpact=dropType==(int)swsDropType_e.swsDropType_VelocityAtImpact;
        bool normalToGravity=targetOrientation==(int)swsDropTargetOrientationType_e.swsDropTargetOrientationType_NormalToGravity;
        Require(velocityAtImpact || dropType==(int)swsDropType_e.swsDropType_DropHeight,"Unsupported saved drop type.");
        Require(normalToGravity || targetOrientation==(int)swsDropTargetOrientationType_e.swsDropTargetOrientationType_ParallelToRefPlane,
                "Unsupported saved target orientation.");
        var geometry=BindDropGeometry(evidence,evidenceFile,sourceDigest,study.Name,study.ConfigurationName,
                                      velocityAtImpact,normalToGravity,flipGravity,flipVelocity);
        var materials=new List<object>();
        var solids=study.SolidManager;
        for (int i=0;i<solids.ComponentCount;i++) {
            int error;
            var component=solids.GetComponentAt(i,out error); Check(error,"Read drop-test component");
            for (int j=0;j<component.SolidBodyCount;j++) {
                var body=component.GetSolidBodyAt(j,out error); Check(error,"Read drop-test solid body");
                materials.Add(new { component=component.ComponentName,body=body.SolidBodyName,
                                    material=DropMaterial(body.GetSolidBodyMaterial()) });
            }
        }
        Require(materials.Count>0,"No active solid materials in the drop-test study.");
        return new {study=study.Name,configuration=study.ConfigurationName,study.AnalysisType,study.MeshType,
            options.LargeDisplacement2,options.ResultFolder,impact,geometry_binding=geometry,materials,
            storage=new {solve_after_impact_s=result.SolutionTimeAfterImpact,start_saving_s=result.SaveResultsStartingTime,
                         plot_count=result.NoOfPlots,graph_step_count=result.NoOfGraphSteps}};
    }

    static bool IsDropClock(double[] times,int count) {
        return count>0 && times.Length==count && times.All(Finite) &&
            times.Skip(1).Select((time,i)=>time>times[i]).All(increases=>increases);
    }

    static object ArchiveDropDisplacements(ICWStudy study, string directory, string cwrHash,
                                           Dictionary<string,object> approvedTimes) {
        var results=study.Results;
        Require(results!=null,"The reopened CWR does not expose drop-test displacements.");
        int error=0;
        double[] times;
        try { times=Numbers(results.GetTimeOrFrequencyAtEachStep2(false,out error)); }
        catch(COMException ex) { error=ex.ErrorCode; times=new double[0]; }
        int nativeClockCode=error;
        int count=results.GetMaximumAvailableSteps();
        bool hasNativeClock=error==0 && IsDropClock(times,count);
        string clockSource="native_displacement_steps", clockDigest=null;
        if(approvedTimes!=null) {
            Keys(approvedTimes,"path sha256");
            string clockPath=TextField(approvedTimes,"path");
            clockDigest=TextField(approvedTimes,"sha256");
            Require(Path.IsPathRooted(clockPath)&&SameDigest(Hash(clockPath),clockDigest),"Approved drop clock file differs.");
            var table=ReadObject(clockPath);
            Keys(table,"schema_version cwr_sha256 step_times_s");
            Require(Number(table["schema_version"],"schema_version")==1 && SameDigest(TextField(table,"cwr_sha256"),cwrHash),
                    "The approved clock names another result database.");
            var samples=table["step_times_s"] as Array;
            Require(samples!=null,"Expected an array of saved step times.");
            var approved=samples.Cast<object>().Select(value=>Number(value,"time in seconds")).ToArray();
            Require(IsDropClock(approved,count)&&SameDigest(Hash(clockPath),clockDigest),
                    "Approved clock must identify every available displacement step in increasing order.");
            if(hasNativeClock)
                Require(Enumerable.Range(0,count).All(i=>Math.Abs(times[i]-approved[i])<=1e-12*Math.Max(1,Math.Abs(times[i]))),
                        "Approved clock differs from native displacement steps.");
            else { times=approved; clockSource="approved_saved_displacement_step_times"; }
        }
        Require(hasNativeClock || approvedTimes!=null,
                "The native clock is unavailable for saved displacement steps (code "+error+
                "). Supply a SHA-256-pinned export of the actual saved step times from this CWR.");
        var mesh=study.Mesh;
        var nodeRows=ArchiveShellRows(ReadTet10NodeTable(mesh),4);
        var positions=nodeRows.ToDictionary(row=>PositiveMeshIndex(row[0]),row=>row.Skip(1).ToArray());
        var tables=ArchiveModalMesh(mesh,Path.Combine(directory,"mesh"));
        var frames=new List<object>();
        for (int i=0;i<times.Length;i++) {
            int step=i+1;
            string name="displacement-"+step.ToString("D6",CultureInfo.InvariantCulture)+".csv";
            var values=Numbers(results.GetTranslationalDisplacement(step,null,
                (int)swsLinearUnit_e.swsLinearUnitMillimeters,out error));
            Check(error,"Read drop-test global displacement step "+step);
            string sha=ExportTet10NodalField(Path.Combine(directory,name),"id,ux_mm,uy_mm,uz_mm",positions,values,5,1,2,3);
            frames.Add(new {step,time_s=times[i],path=name,sha256=sha});
        }
        return new {clock="physical_seconds",clock_source=clockSource,clock_receipt_sha256=clockDigest,native_clock_return_code=nativeClockCode,
                    frame="model_global",nodes=NativeFileReference(directory,"mesh/nodes.csv"),
                    elements=NativeFileReference(directory,"mesh/elements.csv"),mesh=tables,frames};
    }

    static void DropTestStudy(string requestPath, string directory, bool rerun) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        Keys(request,"model model_sha256 study configuration",rerun ? "nominal_mesh_mm geometry_evidence"
             : "cwr cwr_sha256 saved_step_times mesh_only geometry_evidence");
        object meshOption;
        bool hasMeshOption=request.TryGetValue("mesh_only",out meshOption);
        Require(!hasMeshOption || meshOption is bool,"mesh_only must be Boolean.");
        bool meshOnly=hasMeshOption && (bool)meshOption;
        var approvedTimes=request.ContainsKey("saved_step_times")?ObjectAt(request["saved_step_times"],"saved_step_times"):null;
        string source=TextField(request,"model"), expected=TextField(request,"model_sha256");
        string name=TextField(request,"study"), configuration=TextField(request,"configuration");
        Require(Path.IsPathRooted(source) && string.Equals(Path.GetExtension(source),".sldprt",StringComparison.OrdinalIgnoreCase)
                && SameDigest(Hash(source),expected),"Expected the approved drop-test SLDPRT and its SHA-256.");
        object geometryFile;
        var geometry=ArchiveDropGeometryEvidence(request,directory,out geometryFile);
        bool resultRequested=request.ContainsKey("cwr");
        Require(resultRequested==request.ContainsKey("cwr_sha256") && (resultRequested || (!meshOnly && approvedTimes==null))
                && !(meshOnly && approvedTimes!=null),"Supply the archived CWR and its SHA-256 for mesh or saved times.");
        string model=source, cwr=resultRequested ? TextField(request,"cwr") : null,
               cwrDigest=resultRequested ? TextField(request,"cwr_sha256") : null;
        bool owned;
        if (rerun) {
            model=Path.Combine(directory,"drop_"+Guid.NewGuid().ToString("N").Substring(0,12)+".sldprt");
            File.Copy(source,model);
            Require(SameDigest(Hash(model),expected),"Approved model changed during copying.");
            File.SetAttributes(model,FileAttributes.Normal);
            var work=OpenPart(model,false,out owned);
            try {
                var study=SelectStudyByIdentity(work,DropKind,name,configuration);
                Require(study.MeshType==(int)swsMeshType_e.swsMeshTypeSolid,"Drop-test rerun requires a solid mesh.");
                study.DropTestStudyOptions.ResultFolder=directory;
                Require(SameModalPath(study.DropTestStudyOptions.ResultFolder,directory),"Drop-test result folder differs.");
                Write(Path.Combine(directory,"definition-live.json"),SavedDropDefinition(study,expected,geometry,geometryFile));
                var mesh=RemeshArchivedShell(study,request,1.0,directory);
                Write(Path.Combine(directory,"mesh.json"),mesh);
                Check(mesh.code,"Mesh saved drop study");
                Require(!mesh.failed && mesh.nodes>0 && mesh.elements>0,"The drop-test mesh is empty.");
                string[] initial=Directory.GetFiles(directory,"*.cwr");
                Require(initial.Length<=1,"Ambiguous drop-test mesh result database.");
                var initialDigest=initial.Length==1 ? Hash(initial[0]) : null;
                int error=0,warn=0;
                Require(work.Save3(1,ref error,ref warn) && error==0,"Could not save the meshed drop study.");
                int code=study.RunAnalysis();
                ArchiveSolverLogs(directory);
                var final=Directory.GetFiles(directory,"*.cwr").Select(path=>NativeFileReference(directory,Path.GetFileName(path))).ToArray();
                Write(Path.Combine(directory,"solver.json"),new {code,solver_label=((swsRunAnalysisError_e)code).ToString(),
                    sw_version=sw.RevisionNumber(),simulation_version=sim.VersionNumber,mesh_only_cwr_sha256=initialDigest,final});
                Check(code,"Run saved drop study");
                Require(work.Save3(1,ref error,ref warn) && error==0,"Could not save the solved drop study.");
                var databases=Directory.GetFiles(directory,"*.cwr");
                Require(databases.Length==1 && study.Results!=null,"The drop solver did not produce a unique result database.");
                cwr=BoundStudyCwr(study.DropTestStudyOptions.ResultFolder,model,name,databases[0]);
                Require(SameModalPath(cwr,databases[0]) && !SameDigest(Hash(cwr),initialDigest),
                        "The drop result database does not belong to the solved study.");
            } finally { if (owned) sw.CloseDoc(work.GetTitle()); }
            cwrDigest=Hash(cwr);
        }

        if (cwr!=null)
            Require(Path.IsPathRooted(cwr) && SameDigest(Hash(cwr),cwrDigest),"The approved drop CWR differs.");
        string modelDigest=Hash(model);
        var doc=OpenPart(model,true,out owned);
        object definition, displacement=null, reopenedMesh=null;
        try {
            var study=SelectStudyByIdentity(doc,DropKind,name,configuration);
            definition=SavedDropDefinition(study,expected,geometry,geometryFile);
            Write(Path.Combine(directory,"drop-definition.json"),definition);
            if (cwr!=null) {
                string active=BoundStudyCwr(study.DropTestStudyOptions.ResultFolder,model,name,cwr);
                VerifyStudyCwr(active,cwr,cwrDigest);
                if(meshOnly) reopenedMesh=ArchiveModalMesh(study.Mesh,Path.Combine(directory,"mesh"));
                else displacement=ArchiveDropDisplacements(study,directory,cwrDigest,approvedTimes);
                VerifyStudyCwr(active,cwr,cwrDigest);
            }
        } finally { if (owned) sw.CloseDoc(doc.GetTitle()); }
        Require(SameDigest(Hash(source),expected) && SameDigest(Hash(model),modelDigest) &&
                (cwr==null || SameDigest(Hash(cwr),cwrDigest)),"Saved drop inputs changed during readback.");
        Write(Path.Combine(directory,"drop-study.json"),new {schema_version=1,study=name,configuration,model,model_sha256=modelDigest,
            source_sha256=expected,cwr,cwr_sha256=cwrDigest,native_solver_invoked=rerun,
            result_scope=displacement!=null?"reopened_nodal_displacements":(reopenedMesh!=null?"reopened_mesh_only":"definition_only"),
            definition=NativeFileReference(directory,"drop-definition.json"),geometry_evidence=geometryFile,mesh=reopenedMesh,displacement});
    }
}
