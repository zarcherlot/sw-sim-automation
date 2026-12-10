using System;
using System.Globalization;
using System.IO;

public partial class StaticRunner {
    // The launcher resolves paths before invoking this COM-free executable.
    public static int Main(string[] args) {
        try {
            CultureInfo.CurrentCulture=CultureInfo.InvariantCulture;
            string action=args[0], input=args[1], output=args[2], run=args[3], inspection=args[4], inputList=args[5], expected=args[6];
            string remotePath=args.Length>7 ? args[7] : "-", remoteSha=args.Length>8 ? args[8] : "-";
            Require((remotePath=="-")== (remoteSha=="-") && (remotePath=="-" || action=="verify"),
                    "Remote-load evidence requires both a path and digest during verification.");
            if(action=="plan") {
                CreatePlan(input,inspection,output);
                return 0;
            }
            var bundle=new Bundle(run);
            var record=action=="verify" ? ReadPinned(input,expected) : ReadObject(input);
            object kind;
            record.TryGetValue("kind",out kind);
            if(action=="check") {
                if(object.Equals(kind,ShellBendingKind)) {
                    var gates=ReadBendingRun(bundle,bundle.Relative(input),false).gates;
                    Console.WriteLine(Json.Serialize(gates));
                    return gates.valid?0:3;
                }
                var evidence=ReadRun(bundle,bundle.Relative(input),false);
                Console.WriteLine(Json.Serialize(evidence.gates));
                return evidence.gates.valid?0:3;
            }
            var source=ReadObject(inputList);
            var pinned=action=="verify" ? record : null;
            if(pinned!=null && pinned.ContainsKey("schema") && object.Equals(pinned["schema"],"saved-static-study/1")) {
                VerifySavedManifest(pinned,bundle,inputList,source,remotePath,remoteSha);
                return 0;
            }
            Require(remotePath=="-","Remote-load evidence applies to saved-study manifests.");
            if(pinned!=null && pinned.ContainsKey("schema") && object.Equals(pinned["schema"],AssemblyStaticSchema)) {
                Require(SamePath(input,bundle.Local(AssemblyStaticManifest)),
                    "Verify the assembly static manifest in its run directory.");
                var verified=VerifyAssemblyStaticManifest(pinned,bundle,inputList);
                Console.WriteLine(Json.Serialize(new {ok=true,schema=AssemblyStaticSchema,files=bundle.files.Count,
                    study=verified.input.study,configuration=verified.input.configuration,cwr_sha256=verified.cwr_hash}));
                return 0;
            }
            bool fromPlan=source.ContainsKey("kind") && object.Equals(source["kind"],"static_plan");
            if(fromPlan) {
                Keys(source,"kind schema_version source_ref spec_sha256 inspection_sha256 request_sha256 inputs value_mode original_spec matched_faces");
                Require(Number(source["schema_version"],"schema_version")==1,"Unsupported plan provenance.");
            } else {
                Keys(source,"inputs value_mode");
            }
            foreach(var entry in ObjectAt(source["inputs"],"inputs"))
                Keys(ObjectAt(entry.Value,entry.Key),"path sha256","bytes");
            if(action=="verify" && object.Equals(kind,ShellBendingSealKind)) {
                var rebuilt=BuildBendingSeal(bundle,TextField(pinned,"summary"),source,true);
                Require(SameJson(pinned,Json.DeserializeObject(Json.Serialize(rebuilt))),"Shell seal does not match the rebuilt evidence.");
                Console.WriteLine(Json.Serialize(new {ok=true,files=bundle.files.Count,kind=ShellBendingSealKind}));
                return 0;
            }
            if(action=="verify") return Verify(pinned,bundle,source)?0:2;
            Require(action=="seal","Unknown offline action.");
            string provenance=null;
            if(fromPlan)
                // A newly solved plan carries its own frozen copy even if the source plan is external.
                provenance=File.Exists(Path.Combine(Path.GetDirectoryName(input),"provenance.json"))
                    ? bundle.Relative(Path.Combine(Path.GetDirectoryName(input),"provenance.json")) : bundle.Relative(inputList);
            var seal=object.Equals(kind,ShellBendingKind)
                ? BuildBendingSeal(bundle,bundle.Relative(input),source,false)
                : BuildSeal(bundle,bundle.Relative(input),bundle.Relative(inspection),provenance,source,false);
            Write(output,seal);
            Console.WriteLine(Json.Serialize(new {path=output,sha256=Hash(output),files=bundle.files.Count+ObjectAt(source["inputs"],"inputs").Count}));
            return 0;
        } catch(Exception e) {
            Console.Error.WriteLine(Json.Serialize(new {ok=false,error=e.Message}));
            return 2;
        }
    }
}
