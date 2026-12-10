using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static object SavedThermalMaterialProperty(ICWMaterial material, string key) {
        bool dependent;
        double value = material.GetPropertyByName2((int)swsUnitSystem_e.swsUnitSystemSI, key, out dependent);
        Require(Finite(value), "Nonfinite saved " + key);
        double[] raw = null;
        double[][] pairs = null;
        object curve = SavedThermalCurve(dependent,()=>material.GetTemperatureCurveForProperty(key),"temperature_property_pairs");
        var decoded=curve as Dictionary<string,object>;
        object items;
        if (decoded!=null && decoded.TryGetValue("raw",out items)) raw=items as double[];
        if (decoded!=null && (string)decoded["status"]=="available") pairs=(double[][])decoded["temperature_property_pairs"];
        return new {key, scalar_SI=value, temperature_dependent=dependent, raw_curve=raw,
                    temperature_property_pairs=pairs,curve};
    }

    static object SavedThermalCurve(bool enabled, Func<object> read, string coordinatePair = "time_s_factor") {
        if (!enabled) return new {status="disabled"};
        object value;
        try { value=read(); }
        catch (System.Runtime.InteropServices.COMException ex) {
            return new {status="read_failed",error=ex.ErrorCode};
        }
        if (value==null || value==DBNull.Value)
            return new {status="unavailable",raw_type=value==null ? "null" : "DBNull"};
        if (!(value is Array)) return new {status="malformed",raw_type=value.GetType().Name};
        var raw=Numbers(value);
        if (raw.Length<5 || raw.Length%2!=1 || raw[0]!=(raw.Length-1)/2 || !raw.All(Finite))
            return new {status="malformed",raw=raw.All(Finite) ? raw : null};
        var pairs=Enumerable.Range(0,(raw.Length-1)/2).Select(i=>new[]{raw[2*i+1],raw[2*i+2]}).ToArray();
        bool ordered=pairs.Skip(1).Select((p,i)=>p[0]>pairs[i][0]).All(increases=>increases);
        return new Dictionary<string,object> {{"status", ordered ? "available" : "unordered"},
                {"raw",raw},{coordinatePair,pairs}};
    }

    static double? ThermalAmbientKelvin(double value, int temperatureUnit) {
        switch ((swsTemperatureUnit_e)temperatureUnit) {
            case swsTemperatureUnit_e.swsTemperatureUnitKelvin: return value;
            case swsTemperatureUnit_e.swsTemperatureUnitCelsius: return value + 273.15;
            case swsTemperatureUnit_e.swsTemperatureUnitFahrenheit: return (value - 32) * (5.0/9.0) + 273.15;
            default: return null;
        }
    }

    static object ReadThermalShellLoad(IModelDoc2 doc, ICWLoadsAndRestraints load, ICWMesh edgeMesh) {
        string name=load.Name;
        int state=load.State, loadType=load.Type;
        var selections = Enumerable.Range(0,load.EntityCount).Select(i => {
            int type;
            var entity = load.GetEntityAt(i,out type);
            int[] nativeNodes=null;
            if (edgeMesh!=null && entity is IEdge) {
                int count;
                var raw=Numbers(edgeMesh.GetNodeDataFromEntity(entity,out count));
                Require(count>0 && raw.Length==4*count,"Incomplete thermal edge node table: "+name);
                nativeNodes=Enumerable.Range(0,count).Select(j=>PositiveMeshIndex(raw[4*j])).Distinct().OrderBy(id=>id).ToArray();
            }
            return new {slot=i,selection_type=type,geometry=DescribeShellSelection(doc,entity),native_node_ids=nativeNodes};
        }).ToArray();
        object parameters = null;
        var heat = load as ICWHeatPower;
        var temperature = load as ICWTemperature;
        if (loadType==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeHeatFlux) {
            var flux=(ICWHeatFlux)load;
            flux.HeatFluxBeginEdit();
            try { parameters=new {flux.Unit,flux.HFValue,flux.PerUnitLength2,flux.ReverseDirection2,flux.UseTimeCurve2,
                    flux.UseTemperatureCurve2,flux.IncludeThermostat2,
                    base_inward_heat_flux_W_per_m2=flux.Unit==0 && !flux.PerUnitLength2
                        ? (double?)(flux.ReverseDirection2 ? -flux.HFValue : flux.HFValue) : null,
                    time_curve=SavedThermalCurve(flux.UseTimeCurve2,flux.GetTimeCurve),
                    temperature_curve=SavedThermalCurve(flux.UseTemperatureCurve2,flux.GetTemperatureCurve,"temperature_factor")}; }
            finally { Check(flux.HeatFluxEndEdit(),"Read saved heat flux"); }
        } else if (loadType==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeConvection) {
            var film=(ICWConvection)load;
            film.ConvectionBeginEdit();
            try { parameters=new {film.Unit,film.ConvectionCoefficient,film.BulkAmbientTemperature,
                    ambient_temperature_K=ThermalAmbientKelvin(film.BulkAmbientTemperature,film.Unit),
                    film.UseTemperatureCurve2,film.UseTimeCurve2,film.UseBulkTemperatureTimeCurve2,
                    time_curve=SavedThermalCurve(film.UseTimeCurve2,film.GetTimeCurve),
                    temperature_curve=SavedThermalCurve(film.UseTemperatureCurve2,film.GetTemperatureCurve,"temperature_factor"),
                    bulk_temperature_time_curve=SavedThermalCurve(film.UseBulkTemperatureTimeCurve2,film.GetBulkTemperatureTimeCurve,
                        "time_s_bulk_temperature_in_native_unit")}; }
            finally { Check(film.ConvectionEndEdit(),"Read saved convection"); }
        } else if (loadType==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRadiation) {
            var rad=(ICWRadiation)load;
            rad.RadiationBeginEdit();
            try { double? ambient=rad.RadiationType==(int)swsRadiationType_e.swsRadiationTypeSurfaceToAmbient
                        ? (double?)rad.AmbientTemperature : null;
                  parameters=new {rad.Unit,rad.RadiationType,rad.OpenSystem2,rad.Emmisivity,rad.ViewFactor,AmbientTemperature=ambient,
                    ambient_temperature_K=ambient.HasValue ? ThermalAmbientKelvin(ambient.Value,rad.Unit) : null,
                    rad.UseTemperatureCurve2,rad.UseTimeCurve2,
                    time_curve=SavedThermalCurve(rad.UseTimeCurve2,rad.GetTimeCurve),
                    temperature_curve=SavedThermalCurve(rad.UseTemperatureCurve2,rad.GetTemperatureCurve,"temperature_factor")}; }
            finally { Check(rad.RadiationEndEdit(),"Read saved radiation"); }
        } else if (heat != null) {
            heat.HeatPowerBeginEdit();
            try { parameters = new {heat.Unit,heat.HPValue,heat.ReverseDirection2,heat.UseTimeCurve2,
                                    heat.UseTemperatureCurve2,heat.IncludeThermostat2,
                                    time_curve=SavedThermalCurve(heat.UseTimeCurve2,heat.GetTimeCurve),
                                    temperature_curve=SavedThermalCurve(heat.UseTemperatureCurve2,heat.GetTemperatureCurve,"temperature_factor")}; }
            finally { Check(heat.HeatPowerEndEdit(),"Read saved heat power"); }
        } else if (temperature != null) {
            temperature.TemperatureBeginEdit();
            try { parameters = new {temperature.Unit,temperature.TemperatureType,temperature.TemperatureValue,
                                    temperature.UseTimeCurve2,
                                    time_curve=SavedThermalCurve(temperature.UseTimeCurve2,temperature.GetTimeCurve)}; }
            finally { Check(temperature.TemperatureEndEdit(),"Read saved temperature"); }
        }
        return new {Name=name,State=state,Type=loadType,selections,parameters};
    }

    static object SavedThermalMaterial(ICWMaterial material, bool transient) {
        Require(material!=null,"Missing saved thermal material.");
        var keys=transient ? new[]{"KX","KY","KZ","DENS","C"} : new[]{"KX","KY","KZ"};
        return new {material.MaterialName,material.ModelType,material.MaterialUnits,
                    properties=keys.Select(key => SavedThermalMaterialProperty(material,key)).ToArray()};
    }

    static void ReadThermalStudy(string requestPath, string directory, bool shellOnly) {
        string archived = Path.Combine(directory,"request.json");
        File.Copy(requestPath,archived);
        var req = ReadObject(archived);
        Keys(req,"model model_sha256 study configuration","probe_points_m include_edge_nodes solid_mesh_cwr solid_mesh_cwr_sha256");
        bool exportSolid=req.ContainsKey("solid_mesh_cwr");
        Require(exportSolid==req.ContainsKey("solid_mesh_cwr_sha256") && (!exportSolid || !shellOnly),
            "Solid thermal mesh evidence requires both the CWR path and SHA-256 on read-thermal.");
        object include;
        bool hasEdgeOption=req.TryGetValue("include_edge_nodes",out include);
        Require(!hasEdgeOption || include is bool,"include_edge_nodes must be Boolean");
        bool readEdgeNodes=hasEdgeOption && (bool)include;
        string model=Path.GetFullPath(TextField(req,"model")), hash=TextField(req,"model_sha256");
        string name=TextField(req,"study"), config=TextField(req,"configuration");
        Require(SameDigest(Hash(model),hash),"Saved CAD digest differs");
        bool owned;
        var doc=OpenPart(model,true,out owned);
        try {
            var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeThermal,name,config);
            bool shell=study.MeshType==(int)swsMeshType_e.swsMeshTypeSurfaces ||
                       study.MeshType==(int)swsMeshType_e.swsMeshTypeMidSurface;
            Require(shell || (!shellOnly && study.MeshType==(int)swsMeshType_e.swsMeshTypeSolid),
                    shellOnly ? "Expected a saved shell thermal study" : "Expected a saved solid or shell thermal study");
            var options=study.ThermalStudyOptions;
            bool transient=options.SolutionType==(int)swsThermalSolutionType_e.swsThermalSolutionTypeTransient;
            var shells=shell ? Enumerable.Range(0,study.ShellManager.ShellCount).Select(i=>{
                int error;
                var item=study.ShellManager.GetShellAt(i,out error);
                Check(error,"Read saved shell");
                var material=item.GetShellMaterial();
                Require(material!=null,"Shell has no saved material: "+item.Name);
                var faces=Enumerable.Range(0,item.EntityCount).Select(k=>DescribeShellSelection(doc,item.GetEntityAt(k))).ToArray();
                return (object)new {item.Name,item.State,item.Formulation,item.ShellThickness,item.ShellUnit,faces,
                    material=SavedThermalMaterial(material,transient)};
            }).ToArray() : new object[0];
            var solids=new List<object>();
            if (!shell) {
                var manager=study.SolidManager;
                for (int i=0; i<manager.ComponentCount; i++) {
                    int error;
                    var component=manager.GetComponentAt(i,out error);
                    Check(error,"Read saved thermal component");
                    for (int j=0; j<component.SolidBodyCount; j++) {
                        var body=component.GetSolidBodyAt(j,out error);
                        Check(error,"Read saved thermal body");
                        solids.Add(new {component=component.ComponentName,name=body.SolidBodyName,
                                        material=SavedThermalMaterial(body.GetSolidBodyMaterial(),transient)});
                    }
                }
                Require(solids.Count>0,"No saved thermal solid bodies.");
            }
            var loads=study.LoadsAndRestraintsManager;
            var edgeMesh=readEdgeNodes ? study.Mesh : null;
            Require(!readEdgeNodes || (edgeMesh!=null && edgeMesh.NodeCount>0),"Selected edge nodes require a saved mesh");
            var boundaries=Enumerable.Range(0,loads.Count).Select(i=>{
                int error;
                var entry=loads.GetLoadsAndRestraints(i,out error);
                Check(error,"Read thermal boundary");
                return ReadThermalShellLoad(doc,entry,edgeMesh);
            }).ToArray();
            object projection=null;
            if(req.ContainsKey("probe_points_m")) {
                var points=req["probe_points_m"] as IList;
                Require(points!=null && points.Count>0,"Expected global probe coordinates in metres");
                var math=(IMathUtility)sw.GetMathUtility();
                var transform=((IModelView)doc.ActiveView).Transform;
                projection=points.Cast<object>().Select(item=>{
                    NumberArray(item,"probe_points_m",3);
                    var xyz=Numbers(item);
                    var point=(IMathPoint)math.CreatePoint(xyz);
                    var screen=(IMathPoint)point.MultiplyTransform(transform);
                    return new {xyz_m=xyz,screen_xyz=Numbers(screen.ArrayData)};
                }).ToArray();
            }
            Write(Path.Combine(directory,shellOnly ? "thermal-shell.json" : "thermal-study.json"),new {
                model,model_sha256=hash,study=study.Name,configuration=study.ConfigurationName,
                study.AnalysisType,study.MeshType,options.SolutionType,study.Mesh.Quality,
                transient_time=transient ? new {total_time_s=options.TotalTime,increment_s=options.TimeIncrement,
                    use_initial_from_thermal_study=options.UseTemperatureFromThermalStudy2,
                    source_study=options.UseTemperatureFromThermalStudy2 ? options.ThermalStudyNameUsedForInitialTemperature : null,
                    source_study_initial_step=options.TimeSteps} : null,
                representation=shell ? "shell" : "solid",shells,solids,boundaries,saved_view_probe_pixels=projection
            });
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        Require(SameDigest(Hash(model),hash),"Read-only thermal study CAD changed");
        if (exportSolid)
            ArchiveSavedThermalSolidMesh(model,hash,name,config,TextField(req,"solid_mesh_cwr"),
                TextField(req,"solid_mesh_cwr_sha256"),directory);
    }

    static void ArchiveSavedThermalSolidMesh(string model,string modelDigest,string name,string configuration,
                                              string cwr,string cwrDigest,string directory) {
        Require(Path.IsPathRooted(cwr),"Provide the absolute thermal CWR path.");
        bool owned;
        var doc=OpenPart(model,true,out owned);
        try {
            Require(owned,"Close the original part before exporting the saved thermal mesh.");
            var study=SelectStudyByIdentity(doc,(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeThermal,name,configuration,
                item=>item.MeshType==(int)swsMeshType_e.swsMeshTypeSolid);
            string current=BoundStudyCwr(study.ThermalStudyOptions.ResultFolder,model,name,cwr);
            VerifyStudyCwr(current,cwr,cwrDigest);
            var mesh=study.Mesh;
            Require(mesh.Quality==(int)swsMeshQuality_e.swsMeshQualityHigh && mesh.NodeCount>0 && mesh.ElementCount>0,
                "Expected a saved solid Tet10 thermal mesh.");
            var bodies=Bodies(doc);
            Require(bodies.Length==1,"The saved thermal mesh export requires one solid body.");
            string nodes=Path.Combine(directory,"nodes.csv"), elements=Path.Combine(directory,"tet10.csv");
            ExportTet10Tables(mesh,ReadTet10NodeTable(mesh),nodes,elements);
            var boundaries=Faces(bodies[0]).Select(face=>new {
                face=DescribeSelection(doc,face), area_m2=face.GetArea(),
                native_node_ids=Nodes(mesh,face).Keys.OrderBy(id=>id).ToArray()
            }).ToArray();
            var properties=Numbers(bodies[0].GetMassProperties(1));
            Require(properties.Length==12 && properties[3]>0,"Expected positive CAD solid volume.");
            Write(Path.Combine(directory,"thermal-solid-mesh.json"),new {schema_version=1,model,model_sha256=modelDigest,
                cwr=current,cwr_sha256=cwrDigest,study=name,configuration,mesh.NodeCount,mesh.ElementCount,mesh.MeshState,
                representation="Tet10",cad_volume_m3=properties[3],boundaries,
                nodes_sha256=Hash(nodes),elements_sha256=Hash(elements)});
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        Require(SameDigest(Hash(model),modelDigest) && SameDigest(Hash(cwr),cwrDigest),
            "Read-only export changed the thermal model or CWR.");
    }
}
