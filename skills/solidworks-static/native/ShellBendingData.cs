using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;

public partial class StaticRunner {
    const string ShellBendingKind = "shell_bending";
    const string ShellBendingLevelKind = "shell_bending_level";
    const string ShellBendingSealKind = "static_shell_bending_seal";
    const string ShellBendingStudy = "StaticShellBending";
    static readonly string[] ShellTranslationDofs = {"UX", "UY", "UZ"};
    static readonly string[] ShellRotationDofs = {"RX", "RY", "RZ"};

    public sealed class ShellEdgeRegion {
        public string kind, axis;
        public string[] edge_ids;
        public double coordinate_mm, band_mm, expected_length_mm, length_tol_mm;
        public int expected_edge_count;
    }
    public sealed class ShellEdgeRestraint {
        public string kind;
        public ShellEdgeRegion region;
    }
    public sealed class ShellEdgeLoad {
        public string kind, frame, distribution;
        public double[] force_N;
        public ShellEdgeRegion region;
    }
    public sealed class ShellBendingMetric {
        public string quantity, component, aggregation, value_mode, sampling, frame, surface, unit;
        public ShellEdgeRegion region;
        public double[] direction;
    }
    public sealed class ShellBendingRequest {
        public string kind, model, model_sha256, configuration, analysis_type, midsurface_source, thickness_source;
        public int schema_version, load_step, result_step;
        public double thickness_mm, mesh_rel_tol, balance_rel_tol;
        public double[] mesh_mm;
        public MaterialInput material;
        public ShellEdgeRestraint[] restraints;
        public ShellEdgeLoad load;
        public object[] connections;
        public ShellBendingMetric metric;
    }
    public sealed class ShellBendingLevel {
        public string kind = ShellBendingLevelKind;
        public string model, cwr, model_sha256, cwr_sha256, input_sha256, request_sha256, definition_sha256;
        public int nodes, elements, mesh_quality, solver_code;
        public double element_size_mm, force_residual_ratio;
        public double[] applied_force_N;
        public ShellBendingFields live, reopened;
    }
    public sealed class ShellBendingFields {
        public int node, region_nodes, support_nodes;
        public double value_mm, max_support_translation_mm;
        public double[] xyz_m, u_mm, reaction_N, reaction_moment_about_origin_Nm;
        public string node_method, top_stress_error, bottom_stress_error;
        public SavedMaximum global_ures_mm, top_von_MPa, bottom_von_MPa;
    }
    public sealed class ShellBendingGates {
        public bool valid;
        public double? mesh_relative_change;
        public string stop_reason;
    }

    static void ValidateShellEdgeRegion(Dictionary<string,object> region) {
        const string required="kind expected_edge_count expected_length_mm length_tol_mm";
        var kind=TextField(region,"kind");
        if (kind=="cad_edges") {
            Keys(region,required+" edge_ids");
            Require(CadIds(region["edge_ids"],"edge_ids").Length==Number(region["expected_edge_count"],"expected_edge_count"),
                    "Edge ID count differs from the approved edge count.");
        } else {
            Require(kind=="free_edge_band","Specify a CAD edge region or a free edge band.");
            Keys(region,required+" axis coordinate_mm band_mm");
            Axis(TextField(region,"axis"));
            Number(region["coordinate_mm"],"coordinate_mm");
            Require(Number(region["band_mm"],"band_mm")>0,"Use a positive edge band width.");
        }
        Require(region["expected_edge_count"] is int && (int)region["expected_edge_count"]>0,
                "expected_edge_count must be a positive integer.");
        double length=Number(region["expected_length_mm"],"expected_length_mm");
        double tolerance=Number(region["length_tol_mm"],"length_tol_mm");
        Require(tolerance>0 && length>tolerance,
                "Use a positive length tolerance smaller than the expected length.");
    }

    static Dictionary<string,object> BendingMetricRecord(ShellBendingRequest request) {
        var metric=ObjectAt(Json.DeserializeObject(Json.Serialize(request.metric)),"shell metric");
        if(request.metric.direction==null) metric.Remove("direction");
        var region=ObjectAt(metric["region"],"shell metric region");
        if (request.metric.region.edge_ids==null) region.Remove("edge_ids");
        else foreach (var key in new[]{"axis","coordinate_mm","band_mm"}) region.Remove(key);
        return metric;
    }

    static double[] BendingMetricDirection(ShellBendingMetric metric) {
        if(metric.direction!=null) return metric.direction;
        var axis=new double[3];
        axis[Axis(metric.component)]=1.0;
        return axis;
    }

    static ShellBendingRequest ReadShellBendingRequest(Dictionary<string,object> raw) {
        Keys(raw,"kind schema_version model model_sha256 configuration analysis_type midsurface_source thickness_source thickness_mm material connections restraints load load_step result_step metric mesh_mm mesh_rel_tol balance_rel_tol");
        Require(TextField(raw,"kind")==ShellBendingKind && object.Equals(raw["schema_version"],1),
                "Expected a shell_bending request at schema_version 1.");
        Require(TextField(raw,"analysis_type")=="linear_static" &&
                object.Equals(raw["load_step"],1) && object.Equals(raw["result_step"],1),
                "Only linear_static with load_step 1 and result_step 1 is supported.");
        var connections=raw["connections"] as IList;
        Require(connections!=null && connections.Count==0,"Explicit connections and contact are outside the supported single sheet.");
        foreach(string key in new[]{"model","model_sha256","configuration","midsurface_source","thickness_source"}) TextField(raw,key);
        var material=ObjectAt(raw["material"],"material");
        Keys(material,"name young_pa poisson density_kg_m3");
        TextField(material,"name");
        foreach(string key in new[]{"young_pa","poisson","density_kg_m3"}) Number(material[key],key);
        foreach(string key in new[]{"thickness_mm","mesh_rel_tol","balance_rel_tol"}) Number(raw[key],key);
        NumberArray(raw["mesh_mm"],"mesh_mm",-1);
        var restraints=raw["restraints"] as IList;
        Require(restraints!=null && restraints.Count>0,"Define at least one shell edge restraint.");
        foreach(var entry in restraints) {
            var support=ObjectAt(entry,"restraint");
            Keys(support,"kind region");
            string kind=TextField(support,"kind");
            Require(kind=="fixed" || kind=="immovable","Only fixed and immovable shell edge restraints are supported.");
            ValidateShellEdgeRegion(ObjectAt(support["region"],"restraint.region"));
        }
        var load=ObjectAt(raw["load"],"load");
        Keys(load,"kind frame distribution force_N region");
        Require(TextField(load,"kind")=="edge_total_force" && TextField(load,"frame")=="model_global" &&
                TextField(load,"distribution")=="uniform","Only a uniform edge_total_force in model_global is supported.");
        NumberArray(load["force_N"],"load.force_N",3);
        ValidateShellEdgeRegion(ObjectAt(load["region"],"load.region"));
        var metric=ObjectAt(raw["metric"],"metric");
        Keys(metric,"quantity component aggregation value_mode sampling frame surface unit region","direction");
        Require(TextField(metric,"quantity")=="displacement" && TextField(metric,"sampling")=="nodal" &&
                TextField(metric,"value_mode")=="signed" && TextField(metric,"frame")=="model_global" &&
                TextField(metric,"surface")=="midsurface" && TextField(metric,"unit")=="mm" &&
                new[]{"min","max"}.Contains(TextField(metric,"aggregation")),
                "Use a signed min or max nodal displacement component on the midsurface in global mm.");
        var component=TextField(metric,"component");
        if(component=="projection") NumberArray(Field(metric,"direction"),"direction",3);
        else {
            Axis(component);
            Require(!metric.ContainsKey("direction"),"Specify direction only for a shell displacement projection.");
        }
        ValidateShellEdgeRegion(ObjectAt(metric["region"],"metric.region"));

        var r=Json.ConvertToType<ShellBendingRequest>(raw);
        Require(component!="projection" || Math.Abs(Norm(r.metric.direction)-1)<1e-8,
                "A shell displacement projection requires a global unit direction.");
        Require(Path.IsPathRooted(r.model) && Path.GetExtension(r.model).Equals(".sldprt",StringComparison.OrdinalIgnoreCase)
                && SameDigest(r.model_sha256,r.model_sha256),"Use an absolute SLDPRT path and a SHA-256 model fingerprint.");
        Require(r.thickness_mm>0 && r.material.young_pa>0 && r.material.density_kg_m3>0 &&
                r.material.poisson>-1 && r.material.poisson<0.5,"Invalid uniform shell thickness or isotropic material.");
        Require(r.mesh_mm.Length>=2 && r.mesh_mm.All(x=>x>0) &&
                r.mesh_mm.Skip(1).Zip(r.mesh_mm,(finer,coarser)=>finer<coarser).All(x=>x),
                "mesh_mm must contain at least two strictly decreasing positive sizes.");
        Require(r.mesh_rel_tol>0 && r.mesh_rel_tol<1 && r.balance_rel_tol>0 && r.balance_rel_tol<1,
                "Use positive mesh and force balance tolerances below 1.");
        Require(r.load.region.expected_edge_count==1 && Norm(r.load.force_N)>0 && Finite(Norm(r.load.force_N)),
                "edge_total_force requires a single straight free edge and a finite nonzero force.");
        return r;
    }

    static ShellBendingGates ReplayShellBending(ShellBendingRequest request, IList<ShellBendingLevel> levels) {
        var result=new ShellBendingGates {stop_reason="need_refined_pair"};
        if(levels.Count<2) return result;
        var fine=levels[levels.Count-1];
        var coarse=levels[levels.Count-2];
        if(fine.nodes<=coarse.nodes || fine.elements<=coarse.elements) {
            result.stop_reason="mesh_counts_did_not_refine";
            return result;
        }
        double a=fine.reopened.value_mm, b=coarse.reopened.value_mm;
        if(a!=0) result.mesh_relative_change=Math.Abs(a-b)/Math.Abs(a);
        else if(b==0) result.mesh_relative_change=0;
        result.valid=result.mesh_relative_change.HasValue && result.mesh_relative_change.Value<=request.mesh_rel_tol
                && Math.Max(fine.force_residual_ratio,coarse.force_residual_ratio)<=request.balance_rel_tol;
        result.stop_reason=result.valid ? "mesh_and_balance_passed" : "mesh_or_balance_tolerance_exceeded";
        return result;
    }

    static bool SameOptionalPeak(SavedMaximum a, SavedMaximum b) {
        return a==null || b==null ? a==null && b==null : SameMaximum(a,b);
    }

    static bool SameBendingReading(ShellBendingFields a, ShellBendingFields b) {
        if(a.node!=b.node || a.region_nodes!=b.region_nodes || a.support_nodes!=b.support_nodes ||
           a.node_method!=b.node_method || !Close(a.max_support_translation_mm,b.max_support_translation_mm) ||
           !Close(a.value_mm,b.value_mm) || !SameMaximum(a.global_ures_mm,b.global_ures_mm) ||
           !SameOptionalPeak(a.top_von_MPa,b.top_von_MPa) || !SameOptionalPeak(a.bottom_von_MPa,b.bottom_von_MPa)) return false;
        return new[]{a.xyz_m,a.u_mm,a.reaction_N,a.reaction_moment_about_origin_Nm}
            .Zip(new[]{b.xyz_m,b.u_mm,b.reaction_N,b.reaction_moment_about_origin_Nm},
                (left,right)=>left!=null && right!=null && left.Length==3 && right.Length==3 && left.Zip(right,Close).All(x=>x)).All(x=>x);
    }
}
