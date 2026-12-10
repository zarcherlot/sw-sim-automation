using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;

public partial class StaticRunner {
    // Local static contact sets and global component interactions use different enums.
    const int LocalAssemblyBonded = 1, LocalAssemblyFree = 3, GlobalAssemblyFree = 1;

    sealed class AssemblyCreationFace {
        public string instance, id;
    }

    sealed class NewAssemblyStaticInputs {
        public MaterialInput material;
        public AssemblyCreationFace[] fixed_faces;
        public Tuple<AssemblyCreationFace,double[]>[] face_forces;
        public Tuple<AssemblyCreationFace,AssemblyCreationFace>[] bonded_pairs;
    }

    static Dictionary<string,object>[] AssemblyEvidenceRows(object raw, string field) {
        var rows=raw as IList;
        Require(rows!=null,field+" must be an array.");
        return rows.Cast<object>().Select(row=>ObjectAt(row,field)).ToArray();
    }

    static NewAssemblyStaticInputs ReadNewAssemblyStaticInputs(object raw, AssemblyStaticInputs input) {
        var request=ObjectAt(raw,"create");
        Keys(request,"material fixed_faces face_forces bonded_pairs");
        var material=ObjectAt(request["material"],"material");
        Keys(material,"name young_pa poisson density_kg_m3");
        var result=new NewAssemblyStaticInputs {material=new MaterialInput {
            name=TextField(material,"name"), young_pa=Number(material["young_pa"],"young_pa"),
            poisson=Number(material["poisson"],"poisson"), density_kg_m3=Number(material["density_kg_m3"],"density_kg_m3")
        }};
        Require(result.material.young_pa>0 && result.material.poisson>-1 && result.material.poisson<0.5 &&
            result.material.density_kg_m3>0,"Invalid linear isotropic study material.");
        Func<object,AssemblyCreationFace> face=rawFace=>{
            var entry=ObjectAt(rawFace,"creation face");
            Keys(entry,"component face_id");
            string instance=TextField(entry,"component"), id=TextField(entry,"face_id");
            Require(input.instances.ContainsKey(instance),"Unapproved creation face instance: "+instance);
            DecodeCadId(id);
            return new AssemblyCreationFace {instance=instance,id=id};
        };
        result.fixed_faces=AssemblyEvidenceRows(request["fixed_faces"],"fixed_faces").Select(row=>face(row)).ToArray();
        result.face_forces=AssemblyEvidenceRows(request["face_forces"],"face_forces").Select(row=>{
            Keys(row,"face force_N");
            NumberArray(row["force_N"],"force_N",3);
            var vector=((IList)row["force_N"]).Cast<object>().Select(value=>Number(value,"force_N")).ToArray();
            Require(Finite(Norm(vector)) && Norm(vector)>0,"A uniform total face force must be finite and nonzero.");
            return Tuple.Create(face(row["face"]),vector);
        }).ToArray();
        result.bonded_pairs=AssemblyEvidenceRows(request["bonded_pairs"],"bonded_pairs").Select(row=>{
            Keys(row,"source target");
            var source=face(row["source"]);
            var target=face(row["target"]);
            Require(source.instance!=target.instance,"A bonded pair must connect two approved instances.");
            return Tuple.Create(source,target);
        }).ToArray();
        Require(result.fixed_faces.Length>0 && result.face_forces.Length>0 && result.bonded_pairs.Length>0,
            "Provide fixed faces, applied face forces and explicit bonded pairs.");
        foreach (var group in AssemblyEvidenceRows(input.face_groups,"face_groups"))
            Require(TextField(group,"selection_source")=="cad_face","New study result groups must use approved CAD faces.");
        return result;
    }

    // Both the native readback and the offline verifier check the actual persisted definition against the request.
    static void CheckNewAssemblyDefinition(NewAssemblyStaticInputs input, Dictionary<string,object> record,
            Action<string,AssemblyCreationFace> bind) {
        var state=ObjectAt(record["definition"],"new study definition");
        var ids=ObjectAt(record["selection_ids"],"saved selection IDs");
        Action<Dictionary<string,object>,string,AssemblyCreationFace> checkFace=(seen,key,approved)=>{
            Require(TextField(seen,"kind")=="face" && TextField(seen,"instance")==approved.instance,
                "New study selection instance differs: "+key);
            string saved=TextField(ids,key);
            DecodeCadId(saved);
            if (bind!=null) bind(saved,approved);
        };
        var materials=AssemblyEvidenceRows(state["materials"],"study materials");
        Require(materials.Length>0,"No material was saved in the new study.");
        foreach (var row in materials) {
            var material=ObjectAt(row["material"],"saved material");
            var values=ObjectAt(material["properties_SI"],"material properties");
            Require(TextField(material,"name")==input.material.name && Number(material["model_type"],"model_type")==0,
                "The persisted material model differs from approval.");
            foreach (var entry in new[]{new {key="EX",value=input.material.young_pa},new {key="NUXY",value=input.material.poisson},
                                         new {key="DENS",value=input.material.density_kg_m3}}) {
                var property=ObjectAt(values[entry.key],entry.key);
                Require(Equals(property["temperature_curve"],false) && Close(Number(property["value"],entry.key),entry.value),
                    "Saved material property differs from approval: "+entry.key);
            }
        }
        var interactions=ObjectAt(state["contacts"],"study interactions");
        var sets=AssemblyEvidenceRows(interactions["sets"],"local interactions");
        Require(Number(interactions["global_type"],"global interaction")==GlobalAssemblyFree &&
            sets.Length==input.bonded_pairs.Length,"Expected explicit bonds with global interaction set to free.");
        for (int i=0;i<sets.Length;i++) {
            var set=sets[i];
            Require(Number(set["State"],"bond state")==0 && Number(set["ContactSetType"],"bond type")==LocalAssemblyBonded,
                "Expected an active bonded contact set.");
            var pair=input.bonded_pairs[i];
            checkFace(AssemblyEvidenceRows(set["source"],"bond source").Single(),"contacts/"+i+"/source/0",pair.Item1);
            checkFace(AssemblyEvidenceRows(set["target"],"bond target").Single(),"contacts/"+i+"/target/0",pair.Item2);
        }
        var boundaries=AssemblyEvidenceRows(state["boundaries"],"new study boundaries");
        Require(boundaries.Length==1+input.face_forces.Length && boundaries.All(row=>Number(row["state"],"boundary state")==0),
            "Unexpected boundary inventory in the new study.");
        var support=AssemblyEvidenceRows(boundaries[0]["selected"],"fixed faces");
        Require(support.Length==input.fixed_faces.Length &&
            TextField(ObjectAt(boundaries[0]["parameters"],"fixed restraint"),"restraint_type")=="swsRestraintTypeFixed",
            "Expected the approved fully fixed support.");
        for (int i=0;i<support.Length;i++) checkFace(support[i],"boundary/0/"+i,input.fixed_faces[i]);
        for (int i=0;i<input.face_forces.Length;i++) {
            var row=boundaries[i+1];
            var load=input.face_forces[i];
            checkFace(AssemblyEvidenceRows(row["selected"],"loaded face").Single(),"boundary/"+(i+1)+"/0",load.Item1);
            var parameters=ObjectAt(row["parameters"],"saved force");
            var wrench=ObjectAt(row["wrench"],"saved force resultant");
            var force=wrench["force_N"] as IList;
            var mask=parameters["components_enabled"] as IList;
            Require(TextField(parameters,"force_type")=="swsForceTypeForceOrMoment" &&
                TextField(parameters,"unit")=="swsForceUnitNOrNm" && Equals(parameters["nonuniform"],false) &&
                ((IList)parameters["moments_enabled"]).Cast<object>().All(v=>Equals(v,false)) &&
                force!=null && force.Count==3 && mask!=null && mask.Count==3 &&
                Enumerable.Range(0,3).All(axis=>Close(Number(force[axis],"resultant force"),load.Item2[axis]) &&
                    Equals(mask[axis],load.Item2[axis]!=0)),"Saved face force differs from approval.");
        }
    }
}
