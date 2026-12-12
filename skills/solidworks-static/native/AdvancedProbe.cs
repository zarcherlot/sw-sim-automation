
using System;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static ICWStudy SelectStudyByIdentity(IModelDoc2 doc, int? kind, string name, string configuration,
                                          Func<ICWStudy,bool> supportedMesh = null) {
        var manager = sim.ActiveDoc.StudyManager;
        Func<ICWStudy,bool> supported = study => study != null && (!kind.HasValue || study.AnalysisType == kind.Value)
            && (supportedMesh == null || supportedMesh(study));
        var matches = Enumerable.Range(0, manager.StudyCount).Select(manager.GetStudy)
            .Where(study => supported(study) && (name == null || study.Name == name)
                && (configuration == null || study.ConfigurationName == configuration)).ToArray();
        Require(matches.Length == 1, "Found " + matches.Length
            + " matching studies. Check the study name, configuration, analysis type and mesh type against the saved inventory.");
        name = matches[0].Name;
        configuration = matches[0].ConfigurationName;
        int analysis = matches[0].AnalysisType, mesh = matches[0].MeshType;
        Func<ICWStudy,bool> sameStudy = study => study != null && study.Name == name
            && study.ConfigurationName == configuration && study.AnalysisType == analysis && study.MeshType == mesh;
        Require(doc.ConfigurationManager.ActiveConfiguration.Name == configuration || doc.ShowConfiguration2(configuration),
                "Cannot activate the saved study configuration: " + configuration);
        manager = sim.ActiveDoc.StudyManager;
        var indices = Enumerable.Range(0, manager.StudyCount)
            .Where(index => sameStudy(manager.GetStudy(index))).ToArray();
        Require(indices.Length == 1, "Study identity changed after configuration activation.");
        manager.ActiveStudy = indices[0];
        var selected = manager.GetStudy(manager.ActiveStudy);
        Require(sameStudy(selected) && doc.ConfigurationManager.ActiveConfiguration.Name == configuration,
                "Active study/configuration differs.");
        return selected;
    }

    static void ProbeAdvancedStudy(string requestPath,string directory) {
        string frozen = Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request = ReadObject(frozen);
        Keys(request,"model model_sha256 analysis_type","study configuration nominal_mesh_mm");
        string source = TextField(request,"model"), digest = TextField(request,"model_sha256");
        string name = request.ContainsKey("study") ? TextField(request,"study") : null;
        string configuration = request.ContainsKey("configuration") ? TextField(request,"configuration") : null;
        double code = Number(request["analysis_type"],"analysis_type");
        const int frequency = (int)swsAnalysisStudyType_e.swsAnalysisStudyTypeFrequency;
        const int thermal = (int)swsAnalysisStudyType_e.swsAnalysisStudyTypeThermal;
        Require(code == frequency || code == thermal, "probe-advanced supports saved frequency and thermal studies.");
        int kind = (int)code;
        Require(Path.IsPathRooted(source) && string.Equals(Path.GetExtension(source),".sldprt",StringComparison.OrdinalIgnoreCase)
            && SameDigest(Hash(source),digest),"Expected the approved absolute SLDPRT and its SHA-256.");
        var work=Path.Combine(directory,"probe-input");
        Directory.CreateDirectory(work);
        var copy=Path.Combine(work,Path.GetFileName(source));
        Require(sw.GetOpenDocumentByName(Path.GetFileName(source))==null,
            "Close documents with the probe file name before running the private copy.");
        File.Copy(source,copy);
        Require(SameDigest(Hash(copy),digest),"Source model changed while copying.");
        File.SetAttributes(copy,FileAttributes.Normal);
        bool owned;
        var doc=OpenCadPart(copy,false,out owned);
        try {
            Require(owned,"Expected a newly opened advanced study work part.");
            var part=(IPartDoc)doc;
            Func<int,int> count=kindCode=>{
                var bodies=part.GetBodies2(kindCode,false) as Array;
                return bodies==null ? 0 : bodies.Length;
            };
            int solids=count(0), sheets=count(1);
            bool refresh=solids+sheets==0;
            if (refresh) {
                if (configuration!=null && doc.ConfigurationManager.ActiveConfiguration.Name!=configuration)
                    Require(doc.ShowConfiguration2(configuration) && doc.ConfigurationManager.ActiveConfiguration.Name==configuration,
                        "Cannot activate the requested configuration.");
                doc.EditRebuild3();
                if (count(0)+count(1)==0) Require(doc.ForceRebuild3(false),"Failed to rebuild the private probe part.");
            }
            Write(Path.Combine(directory,"bodies.json"),new {solids,sheets,refresh,after_solids=count(0),after_sheets=count(1)});
            Require(count(0)+count(1)>0,"No solid or sheet body in the private probe part.");
            ActivateByPath(doc,copy,true);
            var study = SelectStudyByIdentity(doc,kind,name,configuration);
            if (count(1)>0) {
                var shellData=Enumerable.Range(0,study.ShellManager.ShellCount).Select(i=>{
                    int status;
                    var shell=study.ShellManager.GetShellAt(i,out status);
                    Check(status,"Read native shell");
                    return new {shell.Name,shell.State,shell.ShellThickness,shell.ShellUnit,shell.EntityCount};
                }).ToArray();
                Write(Path.Combine(directory,"shells.json"),new {shellData});
                Require(shellData.All(x=>x.State!=0 || (x.ShellThickness>0 && Finite(x.ShellThickness))),
                    "The reopened probe study has an active shell with missing thickness.");
            }
            object settings;
            string resultFolder;
            if(kind==frequency) {
                var options=study.FrequencyStudyOptions;
                options.ResultFolder=directory;
                resultFolder=options.ResultFolder;
                settings=new {options.NoOfFrequencies,options.UseLowerBoundFrequency2,options.LowerBoundFrequency,options.UpperBoundFrequency,options.ResultFolder};
            } else {
                var options=study.ThermalStudyOptions;
                options.ResultFolder=directory;
                resultFolder=options.ResultFolder;
                settings=new {options.ResultFolder};
            }
            Require(!string.IsNullOrWhiteSpace(resultFolder) && string.Equals(Path.GetFullPath(resultFolder).TrimEnd(Path.DirectorySeparatorChar),
                directory.TrimEnd(Path.DirectorySeparatorChar),StringComparison.OrdinalIgnoreCase),"Probe result folder differs.");
            Write(Path.Combine(directory,"definition.json"),new {study=study.Name,study.ConfigurationName,study.AnalysisType,study.MeshType,settings});
            var mesh=RemeshArchivedShell(study,request,1.0,directory);
            Write(Path.Combine(directory,"mesh.json"),mesh);
            Write(Path.Combine(directory,"mesh-status.json"),new {mesh.code,label=((swsStudyMeshError_e)mesh.code).ToString()});
            Check(mesh.code,"Probe native remesh");
            Require(mesh.nodes>0 && mesh.elements>0 && !mesh.failed,"Probe mesh is empty or failed.");
            var initial=Directory.GetFiles(directory,"*.cwr").Select(x=>new {path=Path.GetFileName(x),sha256=Hash(x)}).ToArray();
            int solver=study.RunAnalysis();
            ArchiveSolverLogs(directory);
            double[] frequencies=null;
            if(solver==0 && kind==frequency) {
                int status;
                var raw=study.Results.GetResonantFrequencies(out status);
                Check(status,"Probe modal eigenvalues");
                frequencies=Numbers(raw);
            }
            var final=Directory.GetFiles(directory,"*.cwr").Select(x=>new {path=Path.GetFileName(x),sha256=Hash(x)}).ToArray();
            var report=new {study=study.Name,study.ConfigurationName,study.AnalysisType,study.MeshType,mesh.nodes,mesh.elements,
                solver,solver_label=((swsRunAnalysisError_e)solver).ToString(),initial,final,frequencies,
                sw_version=sw.RevisionNumber(),simulation_version=sim.VersionNumber};
            Write(Path.Combine(directory,"probe.json"),report);
            Console.WriteLine(Json.Serialize(report));
        } finally {if(owned)sw.CloseDoc(doc.GetTitle());}
        Require(SameDigest(Hash(source),digest),"Approved part changed during the probe.");
    }

    static object RandomStudyPressureLoad(IModelDoc2 doc, ICWLoadsAndRestraints load) {
        var pressure=(ICWPressure)load;
        var selected=Enumerable.Range(0,load.EntityCount).Select(i=>{
            int type;
            var entity=load.GetEntityAt(i,out type);
            return new {selection_type=type,geometry=DescribeShellSelection(doc,entity)};
        }).ToArray();
        pressure.PressureBeginEdit();
        try {
            var raw=pressure.GetTimeCurve();
            return new {pressure.Value,unit_code=pressure.Unit,base_unit=((swsPressureUnit_e)pressure.Unit).ToString(),
                pressure_type=((swsPressureType_e)pressure.PressureType).ToString(),pressure.ReverseDirection2,
                pressure.IncludeNonUniformDistribution2,curve_count_and_pairs=raw==null?null:Numbers(raw),selected};
        } finally {Check(pressure.PressureEndEdit(),"Close random pressure readback");}
    }

    static object ReadRandomSetting(Func<object> read) {
        try { return read(); }
        catch (System.Runtime.InteropServices.COMException ex) {
            return new {available=false, hresult=ex.ErrorCode, error=ex.Message};
        }
    }

    static object RandomStudyDamping(ICWStudy study) {
        var damping=study.DampingOptions;
        if(damping==null) return new {available=false, error="DampingOptions unavailable"};
        var type=(swsDampingType_e)damping.DampingType;
        bool? fromMaterial=null;
        double[] ratios=null;
        double? mass=null, stiffness=null;
        if(type==swsDampingType_e.swsDampingType_Modal) {
            fromMaterial=damping.ComputeFromMaterialDamping2;
            if(fromMaterial==false) {
                var table=damping.GetDampingRatios();
                if(table!=null) ratios=Numbers(table);
            }
        } else if(type==swsDampingType_e.swsDampingType_Rayleigh) {
            double a,b;
            damping.GetRayleighDampingCoefficients(out a,out b);
            mass=a;
            stiffness=b;
        }
        return new {available=true,type_code=(int)type,type_name=type.ToString(),from_material=fromMaterial,
            modal_ratios_raw=ratios,rayleigh_mass_per_s=mass,rayleigh_stiffness_s=stiffness};
    }

    static object RandomStudyResultStorage(ICWStudy study) {
        var storage=study.StudyResultOptions;
        if(storage==null) return new {available=false, error="StudyResultOptions unavailable"};
        int selection; string sensor;
        storage.GetSensorDetailsForGraphsAndPlots(out selection,out sensor);
        var steps=(swsSaveResultsOption_e)storage.SaveResultsForSolutionStepsOption;
        object first=null;
        if(steps==swsSaveResultsOption_e.swsSaveResultsOption_ForSpecifiedSolutionSteps) {
            int start,end,increment;
            storage.GetSolutionStepsSetInformation(1,out start,out end,out increment);
            first=new {set_number=1,start,end,increment};
        }
        return new {available=true,save_steps_option=steps.ToString(),first_step_set=first,
            displacement_velocity=((swsResultsDisplacementAndVelocityOption_e)storage.SaveDisplacementsAndVelocitiesOption).ToString(),
            sensor_option=((swsResultOptionsSensorOption_e)selection).ToString(),sensor_name=sensor};
    }

    static object RandomPressureInventory(IModelDoc2 doc) {
        var manager=sim.ActiveDoc.StudyManager;
        var records=new System.Collections.Generic.List<object>();
        for(int i=0;i<manager.StudyCount;i++) {
            var study=manager.GetStudy(i);
            if(study.AnalysisType!=(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeDynamic ||
               study.DynamicAnalysisSubType!=(int)swsDynamicAnalysisSubType_e.swsDynamicAnalysisSubTypeRandom) continue;
            string name=study.Name,configuration=study.ConfigurationName;
            Require(doc.ConfigurationManager.ActiveConfiguration.Name==configuration || doc.ShowConfiguration2(configuration),
                    "Cannot activate random study configuration");
            manager=sim.ActiveDoc.StudyManager;
            manager.ActiveStudy=i;
            study=manager.GetStudy(manager.ActiveStudy);
            Require(study.Name==name && study.ConfigurationName==configuration &&
                    study.DynamicAnalysisSubType==(int)swsDynamicAnalysisSubType_e.swsDynamicAnalysisSubTypeRandom,
                    "Random study identity changed on activation");
            var options=study.DynamicStudyOptions;
            int correlation,unit,points,selection; double lower,upper,modes;
            int cc=options.GetRandomVibrationCorrelationOption2(out correlation);
            int uc=options.GetRandomVibrationFrequencyUnits2(out unit);
            int lc=options.GetRandomVibrationFrequencyLowerLimit2(out lower);
            int hc=options.GetRandomVibrationFrequencyUpperLimit2(out upper);
            int pc=options.GetRandomVibrationNoOfFrequencyPoints2(out points);
            int mc=options.GetFrequencyOption2(out selection,out modes);
            // Take option snapshots while the study is active, before a pressure edit can invalidate its COM objects.
            int analysis=study.AnalysisType, subtype=study.DynamicAnalysisSubType;
            var damping=ReadRandomSetting(()=>RandomStudyDamping(study));
            var resultStorage=ReadRandomSetting(()=>RandomStudyResultStorage(study));
            var loads=study.LoadsAndRestraintsManager;
            var boundaries=new System.Collections.Generic.List<object>();
            for(int j=0;j<loads.Count;j++) {
                int code; var load=loads.GetLoadsAndRestraints(j,out code); Check(code,"Enumerate random study boundary");
                bool activePressure=load.State==0 && load.Type==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypePressure;
                boundaries.Add(new {load.Name,load.Type,load.State,load.EntityCount,
                    pressure=activePressure?RandomStudyPressureLoad(doc,load):null});
            }
            records.Add(new {study=name,configuration,analysis_type=analysis,subtype,
                correlation_code=cc,correlation_value=correlation,
                correlation_name=cc==0?((swsRandomVibrationCorrelationOption_e)correlation).ToString():null,
                frequency_unit_code=uc,frequency_unit=uc==0?((swsFrequencyUnit_e)unit).ToString():null,
                lower_limit_code=lc,lower_limit=lower,upper_limit_code=hc,upper_limit=upper,
                point_count_code=pc,point_count_setting=points,mode_option_code=mc,mode_selection=selection,
                mode_value=modes,damping,result_storage=resultStorage,boundaries});
        }
        return records;
    }

    static void InspectAdvancedModes(string path, string directory) {
        var records=(Array)ReadObject(path)["models"];
        var report=new System.Collections.Generic.List<object>();
        bool failedRandomInspection=false;
        foreach(var row in records) {
            var input=ObjectAt(row,"model");
            string file=TextField(input,"model"),hash=TextField(input,"sha256");
            var id=Path.GetFileNameWithoutExtension(file);
            object pressureOption;
            bool hasPressureOption=input.TryGetValue("inspect_random_pressure",out pressureOption);
            try {
                Require(SameDigest(Hash(file),hash),"Model fingerprint differs.");
                bool owned;
                var doc=OpenPart(file,true,out owned);
                try {
                    var manager=sim.ActiveDoc.StudyManager;
                    var studies=new System.Collections.Generic.List<object>();
                    for(int index=0;index<manager.StudyCount;index++) {
                        var study=manager.GetStudy(index);
                        if(study.AnalysisType!=1) continue;
                        string configuration=study.ConfigurationName;
                        Require(doc.ConfigurationManager.ActiveConfiguration.Name==configuration || doc.ShowConfiguration2(configuration),
                                "Cannot activate mode study configuration.");
                        manager=sim.ActiveDoc.StudyManager;
                        manager.ActiveStudy=index;
                        study=manager.GetStudy(index);
                        var options=study.FrequencyStudyOptions;
                        var boundaries=new System.Collections.Generic.List<object>();
                        var loads=study.LoadsAndRestraintsManager;
                        for(int i=0;i<loads.Count;i++) {
                            int code;
                            var load=loads.GetLoadsAndRestraints(i,out code);
                            Check(code,"Enumerate saved mode-study boundary");
                            var restraint=load as ICWRestraint;
                            boundaries.Add(new {load.Name,load.Type,load.State,load.EntityCount,restraint_type=load.Type==2 && restraint!=null ? (int?)restraint.RestraintType : null});
                        }
                        studies.Add(new {index,study.Name,study.ConfigurationName,study.MeshType,options.NoOfFrequencies,
                            options.UseSoftSpring2,options.ThermalResults,options.UseLowerBoundFrequency2,
                            options.LowerBoundFrequency,options.UpperBoundFrequency,options.FrequencyCapOption,
                            solid_bodies=Bodies(doc).Length,boundaries});
                    }
                    if(hasPressureOption) {
                        Require(pressureOption is bool,"inspect_random_pressure must be Boolean.");
                        if((bool)pressureOption) {
                            var randomStudies=RandomPressureInventory(doc);
                            Require(SameDigest(Hash(file),hash),"Model changed during random pressure inventory.");
                            Write(Path.Combine(directory,id+"-random-pressure.json"),new {file,model_sha256=hash,studies=randomStudies});
                        }
                    }
                    Require(SameDigest(Hash(file),hash),"Model fingerprint changed.");
                    var value=new {id,file,hash,studies};
                    Write(Path.Combine(directory,id+".json"),value);
                    report.Add(value);
                    Console.WriteLine(Json.Serialize(new {id,studies=studies.Count}));
                } finally {if(owned)sw.CloseDoc(doc.GetTitle());}
            } catch(Exception error) {
                if(hasPressureOption && !object.Equals(pressureOption,false)) failedRandomInspection=true;
                var failure=new {id,file,hash,error=error.Message};
                report.Add(failure);
                Console.WriteLine(Json.Serialize(failure));
            }
        }
        Write(Path.Combine(directory,"inventory-report.json"),report);
        Require(!failedRandomInspection,"Requested random pressure evidence is incomplete. See inventory-report.json.");
    }


    static ICWStudy SelectAdvancedModeStudy(IModelDoc2 doc, string name, string configuration) {
        return SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeFrequency,name,configuration);
    }

    static object ModalMaterial(CWMaterial material) {
        Require(material!=null,"Modal study material is missing.");
        var values=new System.Collections.Generic.Dictionary<string,object>();
        foreach(var key in new[]{"EX","NUXY","DENS","EY","EZ","GXY","NUYZ","PRXY"}) {
            bool temperature;
            var value=material.GetPropertyByName2(0,key,out temperature);
            if(Finite(value)) values.Add(key,new {value,temperature_curve=temperature});
        }
        return new {name=material.MaterialName,model_type=material.ModelType,properties_SI=values};
    }

    static object[] ModalBoundaries(IModelDoc2 doc, ICWStudy study, bool strictSelections, bool includeMeshNodes = true) {
        var reader=study.LoadsAndRestraintsManager;
        var rows=new System.Collections.Generic.List<object>();
        for(int i=0;i<reader.Count;i++) {
            int code;
            var entry=reader.GetLoadsAndRestraints(i,out code);
            Check(code,"Inspect modal boundary");
            int kind;
            var reference=entry.GetReferenceGeometry(out kind);
            var selected=new System.Collections.Generic.List<object>();
            for(int j=0;j<entry.EntityCount;j++) {
                var target=entry.GetEntityAt(j,out kind);
                if(target==null) {
                    if (strictSelections && entry.State==0)
                        Require(kind==0 && j==entry.EntityCount-1 && reference!=null && selected.Count>0,
                                "Unresolved physical selection in " + entry.Name);
                    continue;
                }
                if (strictSelections && reference!=null && sw.IsSame(target,reference)==1) continue;
                int[] nodes=null;
                string nodeError=null;
                if (includeMeshNodes) {
                    try {
                        int count;
                        var raw=study.Mesh.GetNodeDataFromEntity(target,out count) as Array;
                        if(raw!=null && count>0) {
                            var values=Numbers(raw);
                            Require(values.Length==count*4,"Native selected-node layout differs.");
                            nodes=values.Where((value,index)=>index%4==0).Select(PositiveMeshIndex).Distinct().OrderBy(id=>id).ToArray();
                        }
                    } catch(Exception ex) { nodeError=ex.Message; }
                }
                selected.Add(new {entity_type=kind,geometry=DescribeShellSelection(doc,target),nodes,node_error=nodeError});
            }
            object parameters=null;
            string error=null;
            try { parameters=SavedBoundaryParameters(doc,entry); } catch(Exception ex) { error=ex.Message; }
            rows.Add(new {entry.Name,entry.Type,entry.State,selected,reference=DescribeShellSelection(doc,reference),parameters,detail_error=error});
        }
        return rows.ToArray();
    }

    static object ModalContacts(IModelDoc2 doc, ICWStudy study) {
        var manager = study.ContactManager;
        int type, option;
        manager.GetGlobalContact(out type,out option);
        int overrides = 0;
        for (int i=0; i<manager.ContactComponentCount; i++) {
            var component = manager.GetContactComponentAt(i);
            Require(component != null, "Cannot establish an assembly contact override.");
            if (!component.GlobalContact2) overrides++;
        }
        var sheets = ((IPartDoc)doc).GetBodies2(1,false) as Array;
        return new { global_contact = type == (int)swsContactType_e.swsContactTypeFreeOrInsulated ? "free" : "interacting",
            global_type = type, global_option = option, local_sets = manager.ContactSetCount,
            component_overrides = overrides, sheet_bodies = sheets == null ? 0 : sheets.Length };
    }

    static object ModalDefinition(IModelDoc2 doc, ICWStudy study, ICWFrequencyStudyOptions options, bool strictSelections) {
        var materials=new System.Collections.Generic.List<object>();
        if(study.MeshType==0 || study.MeshType==3) {
            var manager=study.SolidManager;
            for(int i=0;i<manager.ComponentCount;i++) {
                int code;
                var component=manager.GetComponentAt(i,out code);
                Check(code,"Read modal component");
                for(int j=0;j<component.SolidBodyCount;j++) {
                    var body=component.GetSolidBodyAt(j,out code);
                    Check(code,"Read modal solid body");
                    materials.Add(new {kind="solid",body.SolidBodyName,material=ModalMaterial(body.GetSolidBodyMaterial())});
                }
            }
        }
        if(study.MeshType==1 || study.MeshType==2 || study.MeshType==3) {
            var manager=study.ShellManager;
            for(int i=0;i<manager.ShellCount;i++) {
                int code;
                var shell=manager.GetShellAt(i,out code);
                Check(code,"Read modal shell");
                var entities=Enumerable.Range(0,shell.EntityCount).Select(index=>DescribeShellSelection(doc,shell.GetEntityAt(index))).ToArray();
                materials.Add(new {kind="shell",shell.Name,shell.State,shell.Formulation,shell.ShellThickness,shell.ShellUnit,
                    shell.ShellOffsetOption,shell.ShellOffsetValue,entities,material=ModalMaterial(shell.GetShellMaterial())});
            }
        }
        if(study.MeshType==3 || study.MeshType==4) {
            var manager=study.BeamManager;
            for(int i=0;i<manager.BeamCount;i++) {
                int code;
                var beam=manager.GetBeamBodyAt(i,out code);
                Check(code,"Read saved modal beam");
                materials.Add(new {kind="beam",beam.BeamBodyName,beam.BeamType,beam.BeamEnd1ConnectionType,beam.BeamEnd2ConnectionType,
                    beam.BeamTorsionalConstant,beam.BeamTorsionalConstantUnit,material=ModalMaterial(beam.GetBeamBodyMaterial())});
            }
        }
        var solidGeometry=Bodies(doc).Select(body=>{
            var properties=Numbers(body.GetMassProperties(1));
            Require(properties.Length==12 && properties[3]>0,"Invalid solid CAD mass properties.");
            return new{body.Name,box_m=Numbers(body.GetBodyBox()),volume_m3=properties[3],
                unit_density_mass_properties=properties};
        }).ToArray();
        return new {study=study.Name,configuration=study.ConfigurationName,analysis_type=study.AnalysisType,
            mesh_type=study.MeshType,mesh_quality=study.Mesh.Quality,materials,solid_geometry=solidGeometry,
            options=new{options.NoOfFrequencies,options.UseSoftSpring2,options.UseLowerBoundFrequency2,options.LowerBoundFrequency,
                options.UpperBoundFrequency,options.FrequencyCapOption,options.ThermalResults},
             contact=ModalContacts(doc,study),reference_axes=ReadModelReferenceAxes(doc),
             boundaries=ModalBoundaries(doc,study,strictSelections)};
    }

    static object ModalShellOptions(ICWStudy study, ICWFrequencyStudyOptions options) {
        var manager=study.ShellManager;
        var shells=new System.Collections.Generic.List<object>();
        for(int i=0;i<manager.ShellCount;i++) {
            int code;
            var shell=manager.GetShellAt(i,out code);
            Check(code,"Read modal shell face sides");
            if(shell.State!=0) continue;
            var sides=Enumerable.Range(0,shell.EntityCount).Select(j=>{
                var face=shell.GetEntityAt(j) as IFace2;
                Require(face!=null,"Expected a saved shell face.");
                return new {cad_normal=Numbers(face.Normal),
                    side=((swsMeshShellNormal_e)study.Mesh.GetShellElementNormalAt(face)).ToString()};
            }).ToArray();
            shells.Add(new {shell.Name,sides});
        }
        return new {solver=((swsSolverType_e)options.SolverType).ToString(),soft_spring=options.UseSoftSpring2,
            options.CheckFlowPressure2,options.CheckRunAsLegacy2,shells};
    }

    static object ArchiveModalMesh(ICWMesh mesh,string directory) {
        Directory.CreateDirectory(directory);
        var nodes=ArchiveShellRows(mesh.GetNodes(),4);
        Require(nodes.Length==mesh.NodeCount && nodes.Select(row=>PositiveMeshIndex(row[0])).Distinct().Count()==nodes.Length,
                "Unexpected modal nodes.");
        var raw=Numbers(mesh.GetElements());
        Require(mesh.ElementCount>0 && raw.Length%mesh.ElementCount==0,"Unexpected modal element table.");
        int width=raw.Length/mesh.ElementCount;
        Require(width>=3 && width<=64,"Unexpected modal element row width.");
        var elems=ArchiveShellRows(raw,width);
        Require(elems.Length==mesh.ElementCount && elems.Select(row=>PositiveMeshIndex(row[0])).Distinct().Count()==elems.Length,
                "Unexpected modal element IDs.");
        var nodeHash=ArchiveShellCsv(directory,"nodes.csv","id,x_m,y_m,z_m",nodes);
        ArchiveShellCsv(directory,"elements-native.csv","id,"+
            string.Join(",",Enumerable.Range(1,width-1).Select(i=>"c"+i)),elems);
        // Native element quality is recomputed upon closing and reopening some shell meshes.
        int connectivityWidth=Math.Min(11,width);
        var elementHash=ArchiveShellCsv(directory,"elements.csv","id,"+
            string.Join(",",Enumerable.Range(1,connectivityWidth-1).Select(i=>"c"+i)),
            elems.Select(row=>row.Take(connectivityWidth).ToArray()));
        return new {nodes=nodes.Length,elements=elems.Length,element_width=width,nodes_sha256=nodeHash,elements_sha256=elementHash};
    }

    static void ExportAdvancedModeMesh(string requestPath,string directory) {
        var request=ReadObject(requestPath);
        Keys(request,"model model_sha256 study configuration mesh_scale","nominal_mesh_mm archive_solid_prestress archive_shell_prestress");
        string model=TextField(request,"model"),digest=TextField(request,"model_sha256");
        string name=TextField(request,"study"),configuration=TextField(request,"configuration");
        double scale=Number(request["mesh_scale"],"mesh_scale");
        object archiveOption;
        bool solidPrestress=false;
        if (request.TryGetValue("archive_solid_prestress",out archiveOption)) {
            Require(archiveOption is bool,"archive_solid_prestress must be Boolean.");
            solidPrestress=(bool)archiveOption;
        }
        bool shellPrestress=false;
        if (request.TryGetValue("archive_shell_prestress",out archiveOption)) {
            Require(archiveOption is bool,"archive_shell_prestress must be Boolean.");
            shellPrestress=(bool)archiveOption;
        }
        Require(!(solidPrestress && shellPrestress),"Select the applicable prestress archive.");
        Require(SameDigest(Hash(model),digest) && Finite(scale) && scale>0,"Native modal input fingerprint or mesh scale differs.");
        File.Copy(requestPath,Path.Combine(directory,"request.json"));
        string copy=Path.Combine(directory,"mode_"+Guid.NewGuid().ToString("N").Substring(0,8)+".sldprt");
        File.Copy(model,copy);
        File.SetAttributes(copy,FileAttributes.Normal);
        bool owned;
        string cwr;
        object live;
        string liveDefinition=Path.Combine(directory,"definition.json");
        string reopenedIdentity=Path.Combine(directory,"definition-reopened.json");
        string closedDefinition=Path.Combine(directory,shellPrestress?"definition-reopened-shell.json":"definition-reopened-solid.json");
        string liveShellOptions=Path.Combine(directory,"shell-options.json");
        string closedShellOptions=Path.Combine(directory,"shell-options-reopened.json");
        var doc=OpenPart(copy,false,out owned);
        try {
            Require(owned,"Approved modal source copy must be newly opened.");
            var study=SelectAdvancedModeStudy(doc,name,configuration);
            var options=study.FrequencyStudyOptions;
            options.ResultFolder=directory;
            string resultFolder=Path.GetFullPath(options.ResultFolder);
            Require(string.Equals(resultFolder.TrimEnd('\\'),Path.GetFullPath(directory).TrimEnd('\\'),
                StringComparison.OrdinalIgnoreCase),"Modal results folder differs.");
            var mesh=RemeshArchivedShell(study,request,scale,directory);
            Write(Path.Combine(directory,"mesh.json"),mesh);
            Check(mesh.code,"Build approved modal mesh");
            Require(mesh.nodes>0 && mesh.elements>0 && !mesh.failed,"Modal mesh failed.");
            if (solidPrestress)
                Require(study.MeshType==0 && study.Mesh.Quality==1,"Prestress archive requires a high-quality solid mesh.");
            if (shellPrestress)
                Require((study.MeshType==1 || study.MeshType==2) && study.Mesh.Quality==1,
                        "Shell prestress archive requires a high-quality shell mesh.");
            Write(liveDefinition,ModalDefinition(doc,study,options,solidPrestress || shellPrestress));
            if (shellPrestress) Write(liveShellOptions,ModalShellOptions(study,options));
            live=ArchiveModalMesh(study.Mesh,Path.Combine(directory,"mesh-live"));
            cwr=BoundStudyCwr(resultFolder,copy,name,Directory.GetFiles(directory,"*.cwr").Single());
            Write(Path.Combine(directory,"solver.json"),new{native_solver_invoked=false,mode="mesh_only",
                mesh_only_cwr_sha256=Hash(cwr),sw_version=sw.RevisionNumber(),simulation_version=sim.VersionNumber});
            int error=0,warnings=0;
            Require(doc.Save3(1,ref error,ref warnings) && error==0,"Cannot save modal mesh work part.");
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        var cwrHash=Hash(cwr);
        var modelHash=Hash(copy);
        doc=OpenPart(copy,true,out owned);
        object reopened;
        bool resultsPresent=false;
        try {
            Require(owned,"Expected new read-only modal work part.");
            var study=SelectAdvancedModeStudy(doc,name,configuration);
            var options=study.FrequencyStudyOptions;
            VerifyStudyCwr(BoundStudyCwr(options.ResultFolder,copy,name,cwr),cwr,cwrHash);
            if (solidPrestress || shellPrestress) {
                Write(closedDefinition,ModalDefinition(doc,study,options,true));
                resultsPresent=study.Results!=null;
            }
            if (shellPrestress) Write(closedShellOptions,ModalShellOptions(study,options));
            reopened=ArchiveModalMesh(study.Mesh,Path.Combine(directory,"mesh-reopened"));
            Write(reopenedIdentity,new {study=study.Name,configuration=study.ConfigurationName,
                analysis_type=study.AnalysisType,mesh_type=study.MeshType,mesh_quality=study.Mesh.Quality,
                contact=ModalContacts(doc,study)});
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        Require(SameJson(Json.DeserializeObject(Json.Serialize(live)),Json.DeserializeObject(Json.Serialize(reopened))),
                "Saved native modal mesh differs on reopen.");
        Require(SameDigest(Hash(model),digest)&&SameDigest(Hash(copy),modelHash)&&SameDigest(Hash(cwr),cwrHash),
                "Native modal model or CWR changed during readback.");
        var summary=new {study=name,configuration,analysis_type=1,mesh_scale=scale,native_solver_invoked=false,
            source_sha256=digest,model=Path.GetFileName(copy),model_sha256=modelHash,cwr=Path.GetFileName(cwr),cwr_sha256=cwrHash,
            definition_sha256=Hash(liveDefinition),reopened_definition_sha256=Hash(reopenedIdentity),reopened};
        var receipt=ObjectAt(Json.DeserializeObject(Json.Serialize(summary)),"modal receipt");
        if (solidPrestress || shellPrestress)
            receipt.Add(shellPrestress?"shell_prestress":"solid_prestress",new {
                live_definition_sha256=Hash(liveDefinition),
                reopened_definition_sha256=Hash(closedDefinition),
                full_live_elements_sha256=Hash(Path.Combine(directory,"mesh-live","elements-native.csv")),
                full_reopened_elements_sha256=Hash(Path.Combine(directory,"mesh-reopened","elements-native.csv")),
                native_results_present=resultsPresent
            });
        if (shellPrestress)
            receipt.Add("shell_options",new {live_sha256=Hash(liveShellOptions),reopened_sha256=Hash(closedShellOptions)});
        Write(Path.Combine(directory,"modal-run.json"),receipt);
        Console.WriteLine(Json.Serialize(receipt));
    }


}
