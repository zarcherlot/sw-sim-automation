using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    static object ReadFixedFaceNodeReactions(ICWStudy study) {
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
                if (face == null) return new { status = "unsupported_fixed_selection" };
                foreach (var node in Nodes(study.Mesh, face)) nodes[node.Key] = node.Value;
            }
        }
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

    static void ReadSolidFields(string requestFile, string dir) {
        var frozen = Path.Combine(dir, "request.json");
        File.Copy(requestFile, frozen);
        var request = ReadObject(frozen);
        Keys(request, "model model_sha256 cwr cwr_sha256 study configuration");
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
        object result;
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
        Write(Path.Combine(dir, "fields.json"), result);
        Console.WriteLine(Json.Serialize(result));
    }
}
