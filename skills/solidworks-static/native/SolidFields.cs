using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static Dictionary<int, double[]> FixedFaceNodes(ICWStudy study) {
        var manager = study.LoadsAndRestraintsManager;
        var nodes = new Dictionary<int, double[]>();
        for (int i = 0; i < manager.Count; i++) {
            int code, selection;
            var item = manager.GetLoadsAndRestraints(i, out code);
            Check(code, "Read boundary for fixed-face reactions");
            if (item.Type != (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint ||
                ((ICWRestraint)item).RestraintType != (int)swsRestraintType_e.swsRestraintTypeFixed) continue;
            for (int j = 0; j < item.EntityCount; j++) {
                var face = item.GetEntityAt(j, out selection) as IFace2;
                if (face == null) return null;
                foreach (var node in Nodes(study.Mesh, face)) nodes[node.Key] = node.Value;
            }
        }
        return nodes;
    }

    static object ReadFixedFaceNodeReactions(ICWStudy study) {
        var nodes = FixedFaceNodes(study);
        if (nodes == null) return new { status = "unsupported_fixed_selection" };
        if (nodes.Count == 0) return new { status = "no_fixed_face_nodes" };
        int error;
        var res = study.Results;
        var data = Numbers(res.GetReactionForcesAndMoments(1, null, (int)swsUnit_e.swsUnitSI, out error));
        Check(error, "Read whole-model nodal reactions");
        Require(data.Length % 9 == 0, "Unexpected nodal reaction table.");
        var seen = new HashSet<int>();
        var force = new double[3];
        var moment = new double[3];
        for (int i = 0; i < data.Length; i += 9) {
            int id = checked((int)data[i]);
            Require(id > 0 && id == data[i], "Invalid reaction mesh node ID.");
            double[] point;
            if (!nodes.TryGetValue(id, out point)) continue;
            Require(seen.Add(id), "Duplicate fixed-face node reaction.");
            var nodalForce = new[] { data[i + 1], data[i + 2], data[i + 3] };
            var armMoment = BendingCross(point, nodalForce);
            for (int axis = 0; axis < 3; axis++) {
                force[axis] += nodalForce[axis];
                moment[axis] += armMoment[axis] + data[i + 5 + axis];
            }
        }
        Require(seen.Count == nodes.Count && force.All(Finite) && moment.All(Finite), "Incomplete fixed-face reactions.");
        return new { status = "measured", scope = "union of fixed-face mesh nodes", frame = "model_global",
            fixed_nodes = nodes.Count, force_N = force, moment_about_global_origin_Nm = moment };
    }

    static object ReadSolidNodalDisplacements(ICWStudy study, SavedMaximum nativePeak) {
        int error;
        var data = Numbers(study.Results.GetTranslationalDisplacement(1, null,
            (int)swsLinearUnit_e.swsLinearUnitMillimeters, out error));
        Check(error, "Read whole-model nodal displacement vectors");
        int nodes = study.Mesh.NodeCount;
        Require(data.Length == 5 * nodes && data.All(Finite), "Incomplete whole-model displacement table.");
        var fixedNodes = FixedFaceNodes(study);
        var seen = new HashSet<int>();
        int fixedSeen = 0;
        double peak = 0, fixedPeak = 0;
        double[] peakVector = null;
        for (int i = 0; i < data.Length; i += 5) {
            int id = checked((int)data[i]);
            Require(id > 0 && id == data[i] && seen.Add(id), "Invalid or duplicate displacement node ID.");
            double x = data[i + 1], y = data[i + 2], z = data[i + 3];
            double magnitude = Math.Sqrt(x*x + y*y + z*z);
            peak = Math.Max(peak, magnitude);
            if (id == nativePeak.node) peakVector = new[] { x, y, z };
            if (fixedNodes != null && fixedNodes.ContainsKey(id)) {
                fixedPeak = Math.Max(fixedPeak, magnitude);
                fixedSeen++;
            }
        }
        // The native extrema and component APIs store the field at single precision.
        double comparisonTolerance = 2e-6 * nativePeak.value;
        Require(peakVector != null && Math.Abs(peak - nativePeak.value) <= comparisonTolerance &&
            Math.Abs(Norm(peakVector) - peak) <= comparisonTolerance, "Nodal vectors do not reproduce the native URES extreme.");
        Require(fixedNodes == null || fixedSeen == fixedNodes.Count, "Incomplete displacement coverage of the fixed faces.");
        string fixedStatus = fixedNodes == null ? "unsupported_fixed_selection" :
            fixedSeen == 0 ? "no_fixed_face_nodes" : "measured";
        return new { static_step = 1, frame = "model_global", nodes, peak_node = nativePeak.node,
            peak_vector_mm = peakVector, max_displacement_from_xyz_mm = peak, native_ures_mm = nativePeak.value,
            comparison_tolerance_mm = comparisonTolerance, fixed_face_status = fixedStatus, fixed_nodes = fixedSeen,
            max_fixed_displacement_mm = fixedSeen > 0 ? (double?)fixedPeak : null };
    }

    static void ReadSolidFields(string requestFile, string dir) {
        var frozen = Path.Combine(dir, "request.json");
        File.Copy(requestFile, frozen);
        var request = ReadObject(frozen);
        Keys(request, "model model_sha256 cwr cwr_sha256 study configuration", "check_nodal_displacements");
        object checkDisplacements;
        bool auditDisplacements = request.TryGetValue("check_nodal_displacements", out checkDisplacements);
        Require(!auditDisplacements || checkDisplacements is bool, "check_nodal_displacements must be a boolean.");
        auditDisplacements = auditDisplacements && (bool)checkDisplacements;
        var model = TextField(request, "model");
        var cwr = TextField(request, "cwr");
        var modelHash = TextField(request, "model_sha256");
        var cwrHash = TextField(request, "cwr_sha256");
        var studyName = TextField(request, "study");
        var configuration = TextField(request, "configuration");
        Require(Path.IsPathRooted(model) && Path.IsPathRooted(cwr)
                && string.Equals(Path.GetExtension(model), ".sldprt", StringComparison.OrdinalIgnoreCase)
                && string.Equals(Path.GetExtension(cwr), ".cwr", StringComparison.OrdinalIgnoreCase)
                && SameDigest(Hash(model), modelHash) && SameDigest(Hash(cwr), cwrHash), "Expected pinned absolute SLDPRT and CWR inputs.");
        Require(sw.GetOpenDocumentByName(model) == null, "Close the saved work model for independent readback.");
        var previous = sw.IActiveDoc2 == null ? null : sw.IActiveDoc2.GetTitle();
        bool owned;
        var doc = OpenPart(model, true, out owned);
        object result, displacementAudit = null;
        try {
            var study = SelectSavedStudy(doc, studyName, configuration);
            var currentCwr = Path.Combine(study.StaticStudyOptions.ResultFolder,
                Path.GetFileNameWithoutExtension(model) + "-" + studyName + ".CWR");
            Require(!study.StaticStudyOptions.LargeDisplacement2 &&
                    string.Equals(Path.GetFullPath(currentCwr), Path.GetFullPath(cwr), StringComparison.OrdinalIgnoreCase),
                    "Selected study does not refer to the approved small-displacement result database.");
            var saved = ReadSavedResults(study);
            var principal = ReadSolidStress(study, swsStressComponent_e.swsStressComponentP1);
            var intensity = ReadSolidStress(study, swsStressComponent_e.swsStressComponentINT);
            Require(intensity.value >= 0, "Invalid nodal stress intensity.");
            object fixedReactions;
            try { fixedReactions = ReadFixedFaceNodeReactions(study); }
            catch (Exception ex) { fixedReactions = new { status = "read_failed", detail = ex.Message }; }
            if (auditDisplacements) displacementAudit = ReadSolidNodalDisplacements(study, saved.ures_max_mm);
            result = new { model, model_sha256 = modelHash, cwr, cwr_sha256 = cwrHash, study = studyName, configuration,
                static_step = 1, scope = "whole-model nodal extrema", stress_recovery = "native SOLIDWORKS nodal results",
                nodes = saved.nodes, elements = saved.elements, mesh_quality = study.Mesh.Quality,
                ures_max_mm = saved.ures_max_mm, von_nodal_max_MPa = saved.von_nodal_max_MPa,
                major_principal_nodal_max_MPa = principal, stress_intensity_nodal_max_MPa = intensity,
                max_shear_nodal_MPa = new SavedMaximum { node = intensity.node, xyz_m = intensity.xyz_m, value = intensity.value / 2 },
                support_reactions = saved.support_reactions, fixed_face_node_reactions = fixedReactions };
        } finally {
            if (owned) sw.CloseDoc(doc.GetTitle());
            if (previous != null) {
                int error = 0;
                sw.ActivateDoc3(previous, false, 0, ref error);
            }
        }
        Require(SameDigest(Hash(model), modelHash) && SameDigest(Hash(cwr), cwrHash), "Readback changed the model or result database.");
        if (displacementAudit != null) Write(Path.Combine(dir, "displacement-audit.json"), displacementAudit);
        Write(Path.Combine(dir, "fields.json"), result);
        Console.WriteLine(Json.Serialize(result));
    }
}
