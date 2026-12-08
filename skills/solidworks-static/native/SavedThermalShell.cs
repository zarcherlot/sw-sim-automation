using System;
using System.Collections;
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
        if (dependent) {
            raw = Numbers(material.GetTemperatureCurveForProperty(key));
            Require(raw.Length >= 5 && raw.Length % 2 == 1 && raw[0] == (raw.Length-1)/2 && raw.All(Finite),
                    "Malformed saved temperature curve for " + key);
            pairs = Enumerable.Range(0, (raw.Length-1)/2).Select(i => new[]{raw[2*i+1], raw[2*i+2]}).ToArray();
        }
        return new {key, scalar_SI=value, temperature_dependent=dependent, raw_curve=raw, temperature_property_pairs=pairs};
    }

    static object SavedThermalTimeFactors(bool enabled, Func<object> read) {
        if (!enabled) return new {status="disabled"};
        object value;
        try { value=read(); }
        catch (System.Runtime.InteropServices.COMException ex) {
            return new {status="read_failed",error=ex.ErrorCode};
        }
        if (value==null || value==DBNull.Value)
            return new {status="unavailable",raw_type=value==null ? "null" : "DBNull"};
        var raw=Numbers(value);
        if (raw.Length<5 || raw.Length%2!=1 || raw[0]!=(raw.Length-1)/2 || !raw.All(Finite))
            return new {status="malformed",raw};
        var pairs=Enumerable.Range(0,(raw.Length-1)/2).Select(i=>new[]{raw[2*i+1],raw[2*i+2]}).ToArray();
        bool ordered=pairs.Skip(1).Select((p,i)=>p[0]>pairs[i][0]).All(increases=>increases);
        return new {status=ordered ? "available" : "unordered",raw,time_s_factor=pairs};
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
            parameters=new {flux.Unit,flux.HFValue,flux.PerUnitLength2,flux.ReverseDirection2,flux.UseTimeCurve2,
                flux.UseTemperatureCurve2,flux.IncludeThermostat2,
                base_inward_heat_flux_W_per_m2=flux.Unit==0 && !flux.PerUnitLength2
                    ? (double?)(flux.ReverseDirection2 ? -flux.HFValue : flux.HFValue) : null,
                time_curve=SavedThermalTimeFactors(flux.UseTimeCurve2,()=>flux.GetTimeCurve())};
        } else if (loadType==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeConvection) {
            var film=(ICWConvection)load;
            film.ConvectionBeginEdit();
            try { parameters=new {film.Unit,film.ConvectionCoefficient,film.BulkAmbientTemperature,
                    ambient_temperature_K=ThermalAmbientKelvin(film.BulkAmbientTemperature,film.Unit),
                    film.UseTemperatureCurve2,film.UseTimeCurve2,film.UseBulkTemperatureTimeCurve2}; }
            finally { Check(film.ConvectionEndEdit(),"Read saved convection"); }
        } else if (loadType==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRadiation) {
            var rad=(ICWRadiation)load;
            rad.RadiationBeginEdit();
            try { double? ambient=rad.RadiationType==(int)swsRadiationType_e.swsRadiationTypeSurfaceToAmbient
                        ? (double?)rad.AmbientTemperature : null;
                  parameters=new {rad.Unit,rad.RadiationType,rad.OpenSystem2,rad.Emmisivity,rad.ViewFactor,AmbientTemperature=ambient,
                    ambient_temperature_K=ambient.HasValue ? ThermalAmbientKelvin(ambient.Value,rad.Unit) : null,
                    rad.UseTemperatureCurve2,rad.UseTimeCurve2}; }
            finally { Check(rad.RadiationEndEdit(),"Read saved radiation"); }
        } else if (heat != null) {
            heat.HeatPowerBeginEdit();
            try { parameters = new {heat.Unit,heat.HPValue,heat.ReverseDirection2,heat.UseTimeCurve2,
                                    heat.UseTemperatureCurve2,heat.IncludeThermostat2,
                                    time_curve=SavedThermalTimeFactors(heat.UseTimeCurve2,()=>heat.GetTimeCurve())}; }
            finally { Check(heat.HeatPowerEndEdit(),"Read saved heat power"); }
        } else if (temperature != null) {
            temperature.TemperatureBeginEdit();
            try { parameters = new {temperature.Unit,temperature.TemperatureType,temperature.TemperatureValue,
                                    temperature.UseTimeCurve2,
                                    time_curve=SavedThermalTimeFactors(temperature.UseTimeCurve2,()=>temperature.GetTimeCurve())}; }
            finally { Check(temperature.TemperatureEndEdit(),"Read saved temperature"); }
        }
        return new {Name=name,State=state,Type=loadType,selections,parameters};
    }

    static void ReadThermalShell(string requestPath, string directory) {
        var req = ReadObject(requestPath);
        Keys(req,"model model_sha256 study configuration","probe_points_m include_edge_nodes");
        object include;
        bool hasEdgeOption=req.TryGetValue("include_edge_nodes",out include);
        Require(!hasEdgeOption || include is bool,"include_edge_nodes must be Boolean");
        bool readEdgeNodes=hasEdgeOption && (bool)include;
        string model=Path.GetFullPath(TextField(req,"model")), hash=TextField(req,"model_sha256");
        string name=TextField(req,"study"), config=TextField(req,"configuration");
        Require(SameDigest(Hash(model),hash),"Saved CAD digest differs");
        File.Copy(requestPath,Path.Combine(directory,"request.json"));
        bool owned;
        var doc=OpenPart(model,true,out owned);
        try {
            Require(doc.ConfigurationManager.ActiveConfiguration.Name==config || doc.ShowConfiguration2(config),
                    "Cannot activate saved thermal configuration");
            var manager=sim.ActiveDoc.StudyManager;
            var ids=Enumerable.Range(0,manager.StudyCount).Where(i=>{
                var s=manager.GetStudy(i);
                return s.Name==name && s.ConfigurationName==config && s.AnalysisType==(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeThermal;
            }).ToArray();
            Require(ids.Length==1,"Expected one saved thermal study with the requested name and configuration");
            manager.ActiveStudy=ids[0];
            var study=manager.GetStudy(manager.ActiveStudy);
            Require(study.Name==name && study.ConfigurationName==config && doc.ConfigurationManager.ActiveConfiguration.Name==config &&
                    (study.MeshType==(int)swsMeshType_e.swsMeshTypeSurfaces || study.MeshType==(int)swsMeshType_e.swsMeshTypeMidSurface),
                    "Expected an active saved shell thermal study");
            var options=study.ThermalStudyOptions;
            bool transient=options.SolutionType==(int)swsThermalSolutionType_e.swsThermalSolutionTypeTransient;
            var shells=Enumerable.Range(0,study.ShellManager.ShellCount).Select(i=>{
                int error;
                var shell=study.ShellManager.GetShellAt(i,out error);
                Check(error,"Read saved shell");
                var material=shell.GetShellMaterial();
                Require(material!=null,"Shell has no saved material: "+shell.Name);
                var keys=transient ? new[]{"KX","KY","KZ","DENS","C"} : new[]{"KX","KY","KZ"};
                var properties=keys.Select(k=>SavedThermalMaterialProperty(material,k)).ToArray();
                var faces=Enumerable.Range(0,shell.EntityCount).Select(k=>DescribeShellSelection(doc,shell.GetEntityAt(k))).ToArray();
                return new {shell.Name,shell.State,shell.Formulation,shell.ShellThickness,shell.ShellUnit,faces,
                    material=new {material.MaterialName,material.ModelType,material.MaterialUnits,properties}};
            }).ToArray();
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
            Write(Path.Combine(directory,"thermal-shell.json"),new {
                model,model_sha256=hash,study=study.Name,configuration=study.ConfigurationName,
                study.AnalysisType,study.MeshType,options.SolutionType,study.Mesh.Quality,
                transient_time=transient ? new {total_time_s=options.TotalTime,increment_s=options.TimeIncrement,
                    use_initial_from_thermal_study=options.UseTemperatureFromThermalStudy2,
                    source_study_initial_step=options.TimeSteps} : null,
                shells,boundaries,saved_view_probe_pixels=projection
            });
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        Require(SameDigest(Hash(model),hash),"Read-only thermal study CAD changed");
    }
}
