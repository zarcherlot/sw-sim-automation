using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;

public partial class StaticRunner {
    const double DropDirectionTolerance = 1e-6;
    const string DropEvidenceFile = "drop-geometry-evidence.json";

    static Dictionary<string,object> ArchiveDropGeometryEvidence(Dictionary<string,object> request, string directory,
                                                                out object evidenceFile) {
        evidenceFile=null;
        object reference;
        if (!request.TryGetValue("geometry_evidence",out reference)) return null;

        var file=ObjectAt(reference,"geometry_evidence");
        Keys(file,"path sha256");
        string path=TextField(file,"path"), digest=TextField(file,"sha256");
        Require(Path.IsPathRooted(path) && SameDigest(digest,digest),
                "Drop geometry evidence requires an absolute path and SHA-256.");
        string archived=Path.Combine(directory,DropEvidenceFile);
        File.Copy(path,archived);
        var evidence=ReadPinned(archived,digest);
        evidenceFile=new {path=DropEvidenceFile,sha256=digest.ToLowerInvariant()};
        return evidence;
    }

    static double[] DropVector(Dictionary<string,object> value, string key, bool unit) {
        var raw=Field(value,key) as IList;
        Require(raw!=null && raw.Count==3,key+" must have three components.");
        var vector=raw.Cast<object>().Select(item=>Number(item,key)).ToArray();
        if (!unit) return vector;
        double norm=Math.Sqrt(vector.Sum(component=>component*component));
        Require(Math.Abs(norm-1)<=DropDirectionTolerance,key+" must be a unit vector.");
        return vector.Select(component=>component/norm).ToArray();
    }

    static double[] DropDirection(Dictionary<string,object> evidence, string field, bool reversed, string reversalSource,
                                  out object description) {
        var directionEvidence=ObjectAt(Field(evidence,field),field);
        Keys(directionEvidence,"reference_direction reversed");
        object statedFlip=Field(directionEvidence,"reversed");
        Require(statedFlip is bool && (bool)statedFlip==reversed,field+" reversal differs from the saved drop setup.");
        var referenceDirection=DropVector(directionEvidence,"reference_direction",true);
        var direction=referenceDirection.Select(component=>reversed ? -component : component).ToArray();
        description=new {reference_direction=referenceDirection,direction,reversed,reversal_source=reversalSource};
        return direction;
    }

    static double DropDot(double[] first, double[] second) {
        return first.Zip(second,(left,right)=>left*right).Sum();
    }

    static object BindDropGeometry(Dictionary<string,object> evidence, object evidenceFile, string modelDigest, string study,
                                   string configuration, bool velocityAtImpact, bool normalToGravity,
                                   bool flipGravity, bool flipVelocity) {
        if (evidence==null) {
            var required=velocityAtImpact ? new[]{"gravity","velocity","target"} : new[]{"gravity","target"};
            return new {status="missing_independent_geometry_evidence",model_sha256=modelDigest,study,configuration,
                        required_fields=required};
        }

        Keys(evidence,"schema_version model_sha256 study configuration frame source gravity target"+
             (velocityAtImpact ? " velocity" : ""));
        Require(Number(Field(evidence,"schema_version"),"schema_version")==1,"Unsupported drop geometry evidence version.");
        Require(SameDigest(modelDigest,TextField(evidence,"model_sha256")) && TextField(evidence,"study")==study &&
                TextField(evidence,"configuration")==configuration,
                "Drop geometry evidence belongs to another CAD, study or configuration.");
        string frame=TextField(evidence,"frame"), source=TextField(evidence,"source");
        Require(frame=="model_global","Drop geometry evidence must use the model_global coordinate frame.");

        object gravity, velocity;
        var gravityDirection=DropDirection(evidence,"gravity",flipGravity,"ICWDropTestSetup.FlipGravityDirection2",out gravity);
        var travelDirection=gravityDirection;
        if (velocityAtImpact)
            travelDirection=DropDirection(evidence,"velocity",flipVelocity,"ICWDropTestSetup.FlipVelocityDirection2",out velocity);
        else
            velocity=new {direction=gravityDirection,source="derived_from_gravity_for_drop_height"};

        var target=ObjectAt(Field(evidence,"target"),"target");
        Keys(target,"point_m normal");
        var point=DropVector(target,"point_m",false);
        var normal=DropVector(target,"normal",true);
        Require(!normalToGravity || Math.Abs(DropDot(normal,gravityDirection))>=1-DropDirectionTolerance,
                "Target plane is inconsistent with the saved normal-to-gravity orientation.");
        Require(DropDot(normal,travelDirection)<-DropDirectionTolerance,
                "Drop travel must point into the target plane through its outward normal.");

        return new {status="bound",binding_source="approved_independent_geometry",source,evidence=evidenceFile,
            model_sha256=modelDigest,study,configuration,frame,gravity,velocity,
            target=new {point_m=point,normal,orientation_type=normalToGravity ? "normal_to_gravity" : "parallel_to_reference_plane",
                        orientation_type_source="ICWDropTestSetup.TargetOrientationType"},
            contact_event="first_geometric_contact"};
    }
}
