using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;

public partial class StaticRunner {
    static double[] RemoteEvidenceVector(Dictionary<string,object> fields, string key) {
        var values = Field(fields,key);
        NumberArray(values,key,3);
        return ((IList)values).Cast<object>().Select(value => Number(value,key)).ToArray();
    }

    static object CheckRemoteLoadEvidence(string evidencePath, string evidenceSha,
                                          Dictionary<string,string> files,
                                          Dictionary<string,object> summary,
                                          Dictionary<string,object> definition,
                                          Dictionary<string,object> reopened, bool? supportMatch) {
        var evidence = ReadPinned(evidencePath,evidenceSha);
        Keys(evidence,"schema audit application_point_mm force_N moment_N_m balance_length_m balance_relative_tolerance");
        Require(TextField(evidence,"schema")=="static-remote-load-evidence/1","Unsupported remote-load evidence schema.");
        var auditReference = ObjectAt(Field(evidence,"audit"),"remote load audit");
        Keys(auditReference,"path sha256");
        var auditPath = TextField(auditReference,"path");
        var auditSha = TextField(auditReference,"sha256");
        Require(Path.IsPathRooted(auditPath),"Remote-load audit must identify an absolute path.");
        var audit = ReadPinned(auditPath,auditSha);
        Require(SameDigest(TextField(audit,"model_sha256"),files[TextField(summary,"model")]) &&
                SameDigest(TextField(audit,"cwr_sha256"),files[TextField(summary,"cwr")]),
                "Remote-load audit does not bind the sealed model and CWR.");
        Require(supportMatch==true && Number(Field(audit,"step"),"audit step")==1,
                "Remote-load evidence requires repeated support readback at static step 1.");
        foreach (var key in new[]{"nodes","elements"})
            Require(SameJson(Field(reopened,key),Field(audit,key)),"Remote-load audit mesh differs: "+key);
        var peak = ObjectAt(Field(reopened,"ures_max_mm"),"reopened URES");
        Require(SameJson(Field(peak,"node"),Field(audit,"peak_node")) &&
                Close(Number(Field(peak,"value"),"reopened URES"),Number(Field(audit,"max_displacement_mm"),"audit URES")),
                "Remote-load audit displacement peak differs from the saved result.");
        double fixtureNodes = Number(Field(audit,"fixture_nodes"),"fixture_nodes");
        double loadNodes = Number(Field(audit,"load_nodes"),"load_nodes");
        double fixedMovement = Number(Field(audit,"max_fixed_displacement_mm"),"max_fixed_displacement_mm");
        Require(fixtureNodes>0 && loadNodes>0 && fixtureNodes==Math.Truncate(fixtureNodes) &&
                loadNodes==Math.Truncate(loadNodes) && fixtureNodes+loadNodes<=Number(reopened["nodes"],"nodes") &&
                fixedMovement>=0 && fixedMovement<1e-9,"Invalid remote-load or fixed-node readback.");

        var observed = ObjectAt(Field(audit,"definition"),"reopened remote definition");
        Require(object.Equals(Field(observed,"scope_readback"),true) &&
                object.Equals(Field(observed,"distributed_supported"),true) &&
                Number(Field(observed,"load_type"),"load_type")==0,
                "Expected a scoped direct remote load on a distributed-capable study.");
        foreach (var key in new[]{"large_displacement","soft_springs","inertial_relief"})
            Require(object.Equals(Field(definition,key),false),"Unexpected saved study option: "+key);
        foreach (var key in new[]{"thermal_results","flow_pressure","contact_sets","component_contacts"})
            Require(Number(Field(definition,key),key)==0,"Unexpected saved study option: "+key);
        var boundaryRows = Field(definition,"boundaries") as IList;
        Require(boundaryRows!=null && boundaryRows.Count==2,"Expected one fixed fixture and one remote load.");
        // Simulation native boundary types 2 (restraint) and 11 (remote load).
        var boundaries = boundaryRows.Cast<object>().Select(value => ObjectAt(value,"saved boundary"))
            .ToDictionary(value => Number(Field(value,"type_code"),"boundary type"));
        Require(boundaries.ContainsKey(2) && boundaries.ContainsKey(11),"Expected one fixed fixture and one remote load.");
        foreach (var item in new[]{new {type=2,name="support_name"},new {type=11,name="remote_load_name"}}) {
            var boundary = boundaries[item.type];
            var faces = Field(boundary,"selected") as IList;
            Require(Number(Field(boundary,"state_raw"),"boundary state")==0 && faces!=null && faces.Count>0 &&
                    faces.Cast<object>().All(face => TextField(ObjectAt(face,"boundary selection"),"kind")=="face") &&
                    TextField(boundary,"name")==TextField(observed,item.name),"Remote-load audit boundary scope differs.");
        }
        var restraint = ObjectAt(Field(boundaries[2],"parameters"),"fixture parameters");
        Require(TextField(restraint,"restraint_type")=="swsRestraintTypeFixed","Audit requires a fully fixed fixture.");

        var point = RemoteEvidenceVector(evidence,"application_point_mm");
        var force = RemoteEvidenceVector(evidence,"force_N");
        var moment = RemoteEvidenceVector(evidence,"moment_N_m");
        Require(point.Zip(RemoteEvidenceVector(observed,"point_mm"),Close).All(matches => matches) &&
                force.Zip(RemoteEvidenceVector(observed,"applied_force_N"),Close).All(matches => matches) &&
                moment.Zip(RemoteEvidenceVector(observed,"applied_moment_N_m"),Close).All(matches => matches),
                "Reopened remote point or signed wrench differs from the approved definition.");
        double length = Number(Field(evidence,"balance_length_m"),"balance_length_m");
        double tolerance = Number(Field(evidence,"balance_relative_tolerance"),"balance_relative_tolerance");
        double forceMagnitude = Norm(force), momentMagnitude = Norm(moment);
        Require(length>0 && tolerance>0 && tolerance<1 && (forceMagnitude>0 || momentMagnitude>0),
                "Remote-load balance needs a positive length, a relative tolerance below one and a nonzero wrench.");
        double forceScale = Math.Max(1,Math.Max(forceMagnitude,momentMagnitude/length));
        double momentScale = Math.Max(1,Math.Max(momentMagnitude,forceMagnitude*length));
        var reaction = RemoteEvidenceVector(audit,"reaction_N");
        var reactionMoment = RemoteEvidenceVector(audit,"reaction_moment_at_remote_point_N_m");
        double forceResidual = Norm(force.Zip(reaction,(a,b) => a+b).ToArray());
        double momentResidual = Norm(moment.Zip(reactionMoment,(a,b) => a+b).ToArray());
        double relative = Math.Max(forceResidual/forceScale,momentResidual/momentScale);
        // Re-reading rounded JSON operands changes nearly cancelling sums at their operand precision.
        // This window reconciles recorded residuals; it has no effect on the approved balance tolerance.
        const double roundoff = 4.440892098500626e-16;
        double forceWindow = 1e-12 + roundoff * (forceMagnitude + Norm(reaction));
        double momentWindow = 1e-12 + roundoff * (momentMagnitude + Norm(reactionMoment));
        double relativeWindow = 1e-12 + Math.Max(forceWindow/forceScale,momentWindow/momentScale);
        Require(Finite(forceScale) && Finite(momentScale) && Finite(relative) &&
                Math.Abs(forceResidual-Number(Field(audit,"force_balance_residual_N"),"recorded force residual"))<=forceWindow &&
                Math.Abs(momentResidual-Number(Field(audit,"moment_balance_residual_N_m"),"recorded moment residual"))<=momentWindow &&
                Math.Abs(relative-Number(Field(audit,"relative_wrench_residual"),"recorded relative residual"))<=relativeWindow,
                "Independent remote force or moment closure conflicts with the archived audit.");
        Require(relative<=tolerance && object.Equals(Field(audit,"force_moment_checks_passed"),true),
                "Independent remote force or moment closure exceeds its approved tolerance.");
        return new { evidence_sha256=evidenceSha, audit_sha256=auditSha, application_point_mm=point,
            force_N=force, moment_N_m=moment, balance_length_m=length, balance_relative_tolerance=tolerance,
            force_balance_residual_N=forceResidual, moment_balance_residual_N_m=momentResidual,
            relative_wrench_residual=relative };
    }
}

