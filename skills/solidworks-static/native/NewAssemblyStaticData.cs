using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;

public partial class StaticRunner {
    const int AssemblyBoltType = 36; // ICWBoltConnector in the native boundary manager.

    // Local static contact sets and global component interactions use different enums.
    const int LocalAssemblyNoPenetration = 0, LocalAssemblyBonded = 1, LocalAssemblyFree = 3, GlobalAssemblyFree = 1;

    sealed class AssemblyCreationFace {
        public string instance, id;
    }

    sealed class AssemblyPrescribedMotion {
        public AssemblyCreationFace face;
        public double?[] translation_mm;
    }

    sealed class AssemblyElasticFoundation {
        public AssemblyCreationFace face;
        public double normal_N_m, shear_N_m;
    }

    sealed class AssemblyRemoteWrench {
        public AssemblyCreationFace face;
        public double[] location_m, force_N, moment_Nm;
    }

    sealed class AssemblyNoPenetrationPair {
        public AssemblyCreationFace source, target;
        public double coefficient;
    }

    sealed class AssemblyBoltEnd {
        public string instance, id;
    }

    sealed class AssemblyBoltInput {
        public AssemblyBoltEnd head, nut;
        public double head_mm, nut_mm, shank_mm, preload_N;
    }

    sealed class NewAssemblyStaticInputs {
        public MaterialInput material;
        public AssemblyCreationFace[] fixed_faces;
        public Tuple<AssemblyCreationFace,double[]>[] face_forces;
        public Tuple<AssemblyCreationFace,AssemblyCreationFace>[] bonded_pairs;
        public Tuple<AssemblyCreationFace,double>[] pressures;
        public AssemblyPrescribedMotion[] prescribed;
        public AssemblyElasticFoundation[] elastic;
        public AssemblyRemoteWrench[] remote;
        public double[] gravity;
        public AssemblyNoPenetrationPair contact;
        public AssemblyBoltInput[] bolts;

        public bool HasExternalLoad {
            get {
                return face_forces.Length+pressures.Length+remote.Length>0 || gravity!=null ||
                    prescribed.Any(m=>m.translation_mm.Any(v=>v.GetValueOrDefault()!=0));
            }
        }

        public IEnumerable<AssemblyCreationFace> SelectedFaces() {
            var faces=fixed_faces.Concat(face_forces.Select(load=>load.Item1))
                .Concat(bonded_pairs.SelectMany(pair=>new[]{pair.Item1,pair.Item2})).Concat(pressures.Select(load=>load.Item1))
                .Concat(prescribed.Select(load=>load.face)).Concat(elastic.Select(load=>load.face)).Concat(remote.Select(load=>load.face));
            return contact==null ? faces : faces.Concat(new[]{contact.source,contact.target});
        }
    }

    static Dictionary<string,object>[] AssemblyEvidenceRows(object raw, string field) {
        var rows=raw as IList;
        Require(rows!=null,field+" must be an array.");
        return rows.Cast<object>().Select(row=>ObjectAt(row,field)).ToArray();
    }

    static Dictionary<string,object>[] OptionalAssemblyRows(Dictionary<string,object> request, string field) {
        return request.ContainsKey(field) ? AssemblyEvidenceRows(request[field],field) : new Dictionary<string,object>[0];
    }

    static double[] AssemblyVector(object raw, string field) {
        NumberArray(raw,field,3);
        return ((IList)raw).Cast<object>().Select(value=>Number(value,field)).ToArray();
    }

    static NewAssemblyStaticInputs ReadNewAssemblyStaticInputs(object raw, AssemblyStaticInputs input) {
        var request=ObjectAt(raw,"create");
        Keys(request,"material fixed_faces face_forces bonded_pairs",
            "pressure_loads gravity_m_s2 prescribed_displacements elastic_supports remote_loads no_penetration_pair bolts");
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
            var vector=AssemblyVector(row["force_N"],"force_N");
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
        result.pressures=OptionalAssemblyRows(request,"pressure_loads").Select(row=>{
            Keys(row,"face pressure_Pa");
            double pressure=Number(row["pressure_Pa"],"pressure_Pa");
            Require(pressure!=0,"Pressure must be nonzero.");
            return Tuple.Create(face(row["face"]),pressure);
        }).ToArray();
        result.gravity=request.ContainsKey("gravity_m_s2") ? AssemblyVector(request["gravity_m_s2"],"gravity_m_s2") : null;
        Require(result.gravity==null || (Finite(Norm(result.gravity)) && Norm(result.gravity)>0),"Invalid gravity acceleration.");
        result.prescribed=OptionalAssemblyRows(request,"prescribed_displacements").Select(row=>{
            Keys(row,"face translation_mm");
            var values=row["translation_mm"] as IList;
            Require(values!=null && values.Count==3,"translation_mm requires three numbers or nulls.");
            var dofs=values.Cast<object>().Select(value=>value==null ? (double?)null : Number(value,"translation_mm")).ToArray();
            Require(dofs.Any(v=>v.HasValue),"Prescribed displacement must set at least one component.");
            return new AssemblyPrescribedMotion {face=face(row["face"]),translation_mm=dofs};
        }).ToArray();
        result.elastic=OptionalAssemblyRows(request,"elastic_supports").Select(row=>{
            Keys(row,"face normal_N_m shear_N_m");
            double normal=Number(row["normal_N_m"],"normal_N_m"), shear=Number(row["shear_N_m"],"shear_N_m");
            Require(normal>=0 && shear>=0 && (normal>0 || shear>0),"An elastic support requires positive stiffness in at least one direction.");
            return new AssemblyElasticFoundation {face=face(row["face"]),normal_N_m=normal,shear_N_m=shear};
        }).ToArray();
        result.remote=OptionalAssemblyRows(request,"remote_loads").Select(row=>{
            Keys(row,"face location_m force_N moment_Nm");
            var force=AssemblyVector(row["force_N"],"force_N");
            var moment=AssemblyVector(row["moment_Nm"],"moment_Nm");
            Require(Finite(Norm(force)) && Finite(Norm(moment)) && (Norm(force)>0 || Norm(moment)>0),"Remote load must have a force or moment.");
            return new AssemblyRemoteWrench {face=face(row["face"]),location_m=AssemblyVector(row["location_m"],"location_m"),
                force_N=force,moment_Nm=moment};
        }).ToArray();
        if (request.ContainsKey("no_penetration_pair")) {
            var pair=ObjectAt(request["no_penetration_pair"],"no_penetration_pair");
            Keys(pair,"source target friction_coefficient");
            result.contact=new AssemblyNoPenetrationPair {source=face(pair["source"]),target=face(pair["target"]),
                coefficient=Number(pair["friction_coefficient"],"friction_coefficient")};
            Require(result.contact.source.instance!=result.contact.target.instance && result.contact.coefficient>=0 &&
                result.contact.coefficient<=1,"No-penetration contact requires distinct instances and a coefficient from 0 to 1.");
        }
        result.bolts=new AssemblyBoltInput[0];
        if (request.ContainsKey("bolts")) {
            var bolts=AssemblyEvidenceRows(request["bolts"],"bolts");
            Require(bolts.Length>=1 && bolts.Length<=2,"Provide one or two bolts per preload study.");
            Func<object,AssemblyBoltEnd> end=value=>{
                var selected=ObjectAt(value,"bolt end");
                Keys(selected,"component edge_id");
                string instance=TextField(selected,"component"), id=TextField(selected,"edge_id");
                Require(input.instances.ContainsKey(instance),"Unapproved bolt end instance: "+instance);
                DecodeCadId(id);
                return new AssemblyBoltEnd {instance=instance,id=id};
            };
            result.bolts=bolts.Select(row=>{
                Keys(row,"head nut head_diameter_mm nut_diameter_mm shank_diameter_mm preload_N");
                var bolt=new AssemblyBoltInput {
                    head=end(row["head"]),nut=end(row["nut"]),
                    head_mm=Number(row["head_diameter_mm"],"head diameter"),
                    nut_mm=Number(row["nut_diameter_mm"],"nut diameter"),
                    shank_mm=Number(row["shank_diameter_mm"],"shank diameter"),preload_N=Number(row["preload_N"],"preload")
                };
                Require(bolt.head.instance!=bolt.nut.instance && bolt.preload_N>0 &&
                    bolt.shank_mm>0 && bolt.head_mm>bolt.shank_mm && bolt.nut_mm>bolt.shank_mm,
                    "A bolt requires two distinct approved instances, positive preload and bearing diameters wider than the shank.");
                return bolt;
            }).ToArray();
            Require(result.bolts.SelectMany(bolt=>new[]{bolt.head,bolt.nut})
                .Select(anchor=>Tuple.Create(anchor.instance,anchor.id)).Distinct().Count()==2*bolts.Length,
                "Each bolt requires its own two approved hole rims.");
        }
        Require(result.fixed_faces.Length+result.elastic.Length+result.prescribed.Length>0,"Provide a supported external restraint.");
        Require(result.HasExternalLoad || result.bolts.Length>0,"Provide an applied load, nonzero prescribed movement or bolt preload.");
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
            sets.Length==input.bonded_pairs.Length+(input.contact==null ? 0 : 1),
            "Expected explicit interactions with global interaction set to free.");
        int bond=0;
        for (int i=0;i<sets.Length;i++) {
            var set=sets[i];
            Require(Number(set["State"],"contact state")==0,"Expected an active local interaction.");
            AssemblyCreationFace source, target;
            if (Number(set["ContactSetType"],"contact type")==LocalAssemblyBonded) {
                Require(bond<input.bonded_pairs.Length,"An unexpected bonded contact set was found.");
                source=input.bonded_pairs[bond].Item1;
                target=input.bonded_pairs[bond++].Item2;
            } else {
                Require(input.contact!=null && Number(set["ContactSetType"],"contact type")==LocalAssemblyNoPenetration &&
                    Number(set["Options"],"contact formulation")==2 &&
                    Equals(set["friction"],input.contact.coefficient>0) &&
                    Close(Number(set["friction_coefficient"],"friction coefficient"),input.contact.coefficient),
                    "Saved surface contact or friction differs from approval.");
                source=input.contact.source;
                target=input.contact.target;
            }
            checkFace(AssemblyEvidenceRows(set["source"],"contact source").Single(),"contacts/"+i+"/source/0",source);
            checkFace(AssemblyEvidenceRows(set["target"],"contact target").Single(),"contacts/"+i+"/target/0",target);
        }
        Require(bond==input.bonded_pairs.Length,"A requested bonded interaction is absent.");
        CheckNewAssemblyBoundaries(input,AssemblyEvidenceRows(state["boundaries"],"new study boundaries"),checkFace);
    }

    static bool AssemblyVectorsMatch(object raw, double[] expected, string field) {
        return AssemblyVector(raw,field).Zip(expected,Close).All(equal=>equal);
    }

    static void CheckNewAssemblyBoundaries(NewAssemblyStaticInputs input, Dictionary<string,object>[] boundaries,
            Action<Dictionary<string,object>,string,AssemblyCreationFace> checkFace) {
        var entries=boundaries.Select((row,index)=>new {row,index,parameters=ObjectAt(row["parameters"],"boundary parameters")}).ToArray();
        Require(entries.All(item=>Number(item.row["state"],"boundary state")==0),"The new study has an inactive boundary.");
        var expected=new Dictionary<string,int> {{"restraint",input.fixed_faces.Length==0 ? 0 : 1},
            {"prescribed_displacement",input.prescribed.Length},{"elastic_support",input.elastic.Length},
            {"force",input.face_forces.Length},{"pressure",input.pressures.Length},
            {"body_gravity",input.gravity==null ? 0 : 1},{"remote_force",input.remote.Length},
            {"bolt",input.bolts.Length}};
        var groups=entries.ToLookup(item=>TextField(item.parameters,"kind"),StringComparer.Ordinal);
        Require(groups.All(group=>expected.ContainsKey(group.Key)) &&
            expected.All(pair=>groups[pair.Key].Count()==pair.Value),"Unexpected boundary inventory in the new study.");
        for (int i=0;i<input.bolts.Length;i++) {
            var bolt=input.bolts[i];
            var entry=input.bolts.Length==1 ? groups["bolt"].Single() : groups["bolt"].SingleOrDefault(item=>
                Number(Field(item.parameters,"request_index"),"bolt request index")==i);
            Require(entry!=null && Number(entry.row["type"],"bolt type")==AssemblyBoltType,
                "A saved native bolt is missing at the approved request index.");
            var p=entry.parameters;
            double head=Number(p["head_diameter_mm"],"head diameter"), nut=Number(p["nut_diameter_mm"],"nut diameter");
            // Some native versions return zero outside the connector editor. The CWR imprint must still match each diameter.
            Require(TextField(p,"nut_instance")==bolt.nut.instance &&
                (head==0 || Close(head,bolt.head_mm)) && (nut==0 || Close(nut,bolt.nut_mm)) &&
                Close(Number(p["shank_diameter_mm"],"shank diameter"),bolt.shank_mm) &&
                Close(Number(p["preload_N"],"axial preload"),bolt.preload_N),
                "Saved bolt parameters differ from approval.");
            if (input.bolts.Length>1) {
                Require(TextField(p,"head_instance")==bolt.head.instance &&
                    TextField(p,"approved_head_edge_id")==bolt.head.id && TextField(p,"approved_nut_edge_id")==bolt.nut.id &&
                    Close(Number(p["young_pa"],"bolt Young's modulus"),input.material.young_pa) &&
                    Close(Number(p["poisson"],"bolt Poisson ratio"),input.material.poisson) &&
                    Equals(Field(p,"rigid_coupling"),true),"Saved bolt anchor or coupling differs from approval.");
            }
        }
        Action<string,int,AssemblyCreationFace[]> selection=(kind,idx,approved)=>{
            var entry=groups[kind].ElementAt(idx);
            var saved=AssemblyEvidenceRows(entry.row["selected"],"boundary selections");
            Require(saved.Length==approved.Length,"Boundary selection count differs: "+kind);
            for (int i=0;i<saved.Length;i++) checkFace(saved[i],"boundary/"+entry.index+"/"+i,approved[i]);
        };
        if (input.fixed_faces.Length>0) {
            selection("restraint",0,input.fixed_faces);
            Require(TextField(groups["restraint"].Single().parameters,"restraint_type")=="swsRestraintTypeFixed",
                "Expected the approved fully fixed support.");
        }
        for (int i=0;i<input.prescribed.Length;i++) {
            var approved=input.prescribed[i];
            selection("prescribed_displacement",i,new[]{approved.face});
            var p=groups["prescribed_displacement"].ElementAt(i).parameters;
            var actual=(IList)p["translation_mm"];
            Require(actual.Count==3 && Enumerable.Range(0,3).All(axis=>approved.translation_mm[axis].HasValue ?
                actual[axis]!=null && Close(Number(actual[axis],"prescribed translation"),approved.translation_mm[axis].Value) :
                actual[axis]==null),"Saved displacement directions or values differ from approval.");
        }
        for (int i=0;i<input.elastic.Length;i++) {
            var approved=input.elastic[i];
            selection("elastic_support",i,new[]{approved.face});
            var p=groups["elastic_support"].ElementAt(i).parameters;
            Require(TextField(p,"unit")=="swsUnitSI" && TextField(p,"stiffness_type")=="swsStiffnessTypeTotal" &&
                Close(Number(p["normal_stiffness"],"normal stiffness"),approved.normal_N_m) &&
                Close(Number(p["shear_stiffness"],"shear stiffness"),approved.shear_N_m),"Saved elastic support differs from approval.");
        }
        for (int i=0;i<input.face_forces.Length;i++) {
            var load=input.face_forces[i];
            selection("force",i,new[]{load.Item1});
            var entry=groups["force"].ElementAt(i);
            var p=entry.parameters;
            var mask=(IList)p["components_enabled"];
            Require(TextField(p,"force_type")=="swsForceTypeForceOrMoment" && TextField(p,"unit")=="swsForceUnitNOrNm" &&
                Equals(p["nonuniform"],false) && ((IList)p["moments_enabled"]).Cast<object>().All(v=>Equals(v,false)) &&
                mask.Count==3 && Enumerable.Range(0,3).All(axis=>Equals(mask[axis],load.Item2[axis]!=0)) &&
                AssemblyVectorsMatch(ObjectAt(entry.row["wrench"],"force resultant")["force_N"],load.Item2,"force_N"),
                "Saved face force differs from approval.");
        }
        for (int i=0;i<input.pressures.Length;i++) {
            var load=input.pressures[i];
            selection("pressure",i,new[]{load.Item1});
            var p=groups["pressure"].ElementAt(i).parameters;
            Require(Close(Number(p["value"],"pressure"),Math.Abs(load.Item2)) && Equals(p["reverse_direction"],load.Item2<0),
                "Saved pressure magnitude or direction differs from approval.");
        }
        if (input.gravity!=null)
            Require(AssemblyVectorsMatch(groups["body_gravity"].Single().parameters["acceleration_in_reference_frame"],
                input.gravity,"gravity_m_s2"),"Saved gravity differs from approval.");
        for (int i=0;i<input.remote.Length;i++) {
            var load=input.remote[i];
            selection("remote_force",i,new[]{load.face});
            var p=groups["remote_force"].ElementAt(i).parameters;
            Require(AssemblyVectorsMatch(p["location_m"],load.location_m,"remote location") &&
                AssemblyVectorsMatch(p["force_N"],load.force_N,"remote force") &&
                AssemblyVectorsMatch(p["moment_Nm"],load.moment_Nm,"remote couple"),"Saved remote load differs from approval.");
        }
    }
}
