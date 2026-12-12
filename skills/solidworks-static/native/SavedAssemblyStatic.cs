using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    static string[] StoredAssemblyDependencies(string model) {
        var entries=sw.GetDocumentDependencies2(model,false,false,false) as Array;
        if (entries==null) return new string[0];
        Require(entries.Length%2==0,"Unexpected native file dependency table: "+model);
        var paths=entries.Cast<string>().Where((value,index)=>index%2==1).ToArray();
        Require(paths.All(path=>Path.IsPathRooted(path)),"Unresolved stored file reference: "+model);
        return paths.Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
    }

    static Dictionary<string,string[]> CheckStoredAssemblyReferences(string folder,
            Dictionary<string,HashSet<string>> graph, bool requireLocal) {
        var references=new Dictionary<string,string[]>(StringComparer.OrdinalIgnoreCase);
        foreach (var file in graph) {
            string path=Path.Combine(folder,file.Key);
            var expected=file.Value.ToDictionary(Path.GetFileName,StringComparer.OrdinalIgnoreCase);
            var saved=StoredAssemblyDependencies(path);
            Require(saved.Length==expected.Count && saved.All(child=>expected.ContainsKey(Path.GetFileName(child))),
                "Stored dependencies differ from the approved active component graph: "+path);
            references.Add(file.Key,saved.Select(child=>{
                string relative=expected[Path.GetFileName(child)];
                Require(!requireLocal || SameModalPath(child,Path.Combine(folder,relative)),
                    "Stored reference points outside the work copy: "+child);
                return relative;
            }).OrderBy(child=>child,StringComparer.OrdinalIgnoreCase).ToArray());
        }
        return references;
    }

    static Dictionary<string,string> CopyAssemblyPackage(AssemblyStaticInputs input, string work,
            Dictionary<string,HashSet<string>> graph, string directory) {
        string sourceFolder=Path.GetDirectoryName(input.model);
        foreach (var entry in input.files.Concat(new[]{new KeyValuePair<string,string>(input.ModelFile,input.model_hash)})) {
            string destination=Path.Combine(work,entry.Key);
            Directory.CreateDirectory(Path.GetDirectoryName(destination));
            File.Copy(Path.Combine(sourceFolder,entry.Key),destination);
            File.SetAttributes(destination,FileAttributes.Normal);
            Require(SameDigest(Hash(destination),entry.Value),"Assembly file changed during copying: "+entry.Key);
        }
        var remapped=new List<object>();
        foreach (var parent in graph.Where(file=>file.Value.Count>0)) {
            string assembly=Path.Combine(work,parent.Key);
            var children=parent.Value.ToDictionary(Path.GetFileName,StringComparer.OrdinalIgnoreCase);
            foreach (string saved in StoredAssemblyDependencies(assembly)) {
                string relative=children[Path.GetFileName(saved)];
                string target=Path.Combine(work,relative);
                if (SameModalPath(saved,target)) continue;
                Require(sw.ReplaceReferencedDocument(assembly,saved,target),
                    "Cannot persist the work copy reference: "+parent.Key+" -> "+relative);
                remapped.Add(new {assembly=parent.Key,stored_source=saved,work_reference=relative});
            }
        }
        var stored=CheckStoredAssemblyReferences(work,graph,true);
        var components=input.files.Keys.ToDictionary(file=>file,file=>Hash(Path.Combine(work,file)),StringComparer.OrdinalIgnoreCase);
        Require(input.files.Where(pair=>AssemblyFileType(pair.Key,".sldprt")).All(pair=>SameDigest(components[pair.Key],pair.Value)),
            "A part changed while rebinding assembly references.");
        Write(Path.Combine(directory,"cad-copy.json"),new {component_sha256=components,model_sha256=Hash(Path.Combine(work,input.ModelFile)),
            saved_references=stored,remapped});
        return components;
    }

    static IModelDoc2[] AssemblySessionDocuments() {
        var docs=sw.GetDocuments() as Array;
        return docs==null ? new IModelDoc2[0] : docs.Cast<IModelDoc2>().ToArray();
    }

    static void WithAssemblyPackage(string model, AssemblyStaticInputs input, bool readOnly, Action<IModelDoc2,int> action) {
        var names=new HashSet<string>(input.files.Keys.Select(Path.GetFileName),StringComparer.OrdinalIgnoreCase) {input.ModelFile};
        Func<IModelDoc2,bool> belongs=doc=>names.Contains(Path.GetFileName(doc.GetPathName()));
        Require(!AssemblySessionDocuments().Any(belongs),"Close open documents with the assembly or component file names first.");
        string cwd=sw.GetCurrentWorkingDirectory();
        string previous=sw.IActiveDoc2==null ? null : sw.IActiveDoc2.GetTitle();
        IModelDoc2 assembly=null;
        bool finished=false;
        try {
            Require(sw.SetCurrentWorkingDirectory(Path.GetDirectoryName(model)),"Cannot set the assembly search directory.");
            // Resolve the approved shell configuration before opening Simulation.
            // Creating a missing body *after* study activation can silently create
            // a fresh shell with zero thickness and lose the saved assignment.
            if (input.weldParts!=null) foreach (var part in input.weldParts) {
                string path=Path.Combine(Path.GetDirectoryName(model),part.Key);
                int status=0,warning=0;
                var child=sw.OpenDoc6(path,(int)swDocumentTypes_e.swDocPART,
                    (int)(swOpenDocOptions_e.swOpenDocOptions_Silent | swOpenDocOptions_e.swOpenDocOptions_ReadOnly),
                    part.Value,ref status,ref warning);
                Require(child!=null && status==0 && SameModalPath(path,child.GetPathName())
                    && child.ConfigurationManager.ActiveConfiguration.Name==part.Value,"Cannot preload the approved shell configuration.");
                var sheet=(IPartDoc)child;
                if (sheet.GetBodies2((int)swBodyType_e.swSheetBody,false)==null &&
                    sheet.GetBodies2((int)swBodyType_e.swSolidBody,false)==null)
                    Require(child.ForceRebuild3(false),"The shell body cache is unavailable.");
            }
            int warnings;
            assembly=OpenModalAssembly(model,input.configuration,readOnly,out warnings);
            action(assembly,warnings);
            finished=true;
        } finally {
            try {
                try {
                    if (assembly!=null) sw.CloseDoc(assembly.GetTitle());
                    foreach (var opened in AssemblySessionDocuments().Where(belongs)) {
                        var stillOpen=sw.GetOpenDocumentByName(opened.GetPathName()) as IModelDoc2;
                        if (stillOpen!=null) sw.CloseDoc(stillOpen.GetTitle());
                    }
                    Require(!AssemblySessionDocuments().Any(belongs),"Assembly or component documents remained loaded after close.");
                } finally {
                    if (!string.IsNullOrEmpty(cwd)) sw.SetCurrentWorkingDirectory(cwd);
                    if (previous!=null) {
                        int status=0;
                        sw.ActivateDoc3(previous,false,0,ref status);
                    }
                }
            } catch (COMException cleanupError) {
                if (finished) throw;
                Console.Error.WriteLine("Assembly session cleanup: "+cleanupError.Message);
            }
        }
    }

    static void SaveAssemblyStaticCopy(IModelDoc2 doc, string path) {
        int errors=0, warnings=0;
        doc.SetSaveFlag();
        bool saved=doc.Save3((int)swSaveAsOptions_e.swSaveAsOptions_Silent,ref errors,ref warnings);
        Write(path,new {saved,errors,warnings});
        Require(saved && errors==0,"Could not save the assembly study: "+errors);
    }

    static SavedMeshAttempt MeshSavedAssembly(ICWStudy study, AssemblyStaticInputs input, string directory) {
        var mesh=study.Mesh;
        mesh.Unit=MeshMetres;
        Require(mesh.Unit==MeshMetres,"Cannot establish assembly mesh input in metres.");
        var mesher=mesh.MesherType;
        int controls=mesh.MeshControlCount;
        bool standard=mesher==(int)swsMesherType_e.swsMesherTypeStandard;
        double size=standard ? mesh.ElementSize : mesh.MaxElementSize;
        double lower=standard ? mesh.Tolerance : mesh.MinElementSize;
        string basis="saved_lengths";
        bool defaults=size==0 && lower==0 && mesh.MeshState==(int)swsMeshState_e.swsMeshStateNoMesh &&
            mesh.NodeCount==0 && mesh.ElementCount==0;
        if (defaults) {
            if (standard) mesh.GetDefaultElementSizeAndTolerance(MeshMetres,out size,out lower);
            else mesh.GetDefaultMaxAndMinElementSize(MeshMetres,out size,out lower);
            basis="native_defaults_for_unmeshed_study";
        }
        double upperScaled=size*input.scale, lowerScaled=lower*input.scale;
        Require(Finite(upperScaled) && Finite(lowerScaled) && upperScaled>=lowerScaled && lowerScaled>0,
            "Missing or invalid assembly mesh lengths.");
        var result=standard && !defaults ?
            CreateRerunMesh(study,mesh,MeshMetres,input.scale,null,null,directory) :
            CreateSavedMesh(study,mesh,MeshMetres,upperScaled,lowerScaled,true);
        Write(Path.Combine(directory,"mesh-basis.json"),new {basis,unscaled_upper_m=size,unscaled_lower_m=lower,mesher,controls});
        return result;
    }

    static string AssemblyCwrDigest(string directory, string cwr, bool required) {
        var files=Directory.GetFiles(directory,"*.cwr",SearchOption.AllDirectories);
        Require(files.Length==0 || (files.Length==1 && SameModalPath(files[0],cwr) && new FileInfo(files[0]).Length>0),
            "Unexpected or empty assembly result database.");
        Require(!required || files.Length==1,"The assembled study did not write a current CWR.");
        return files.Length==0 ? null : Hash(cwr);
    }

    static void VerifyAssemblyActiveCwr(ICWStudy study, string model, string cwr, string digest) {
        string active=BoundStudyCwr(study.StaticStudyOptions.ResultFolder,model,study.Name,cwr);
        Require(SameModalPath(active,cwr),"The study result folder points outside this run.");
        VerifyStudyCwr(active,cwr,digest);
    }

    static object[] AssemblyInventory(Bundle bundle, IEnumerable<string> entries) {
        return entries.OrderBy(file=>file,StringComparer.Ordinal)
            .Select(file=>(object)new {path=file,length=new FileInfo(bundle.Local(file)).Length,sha256=Hash(bundle.Local(file))})
            .ToArray();
    }

    static void ReopenAssemblyStatic(AssemblyStaticInputs input, string model, string modelHash, string cwr, string cwrHash,
            Dictionary<string,string> components, Dictionary<string,object> sourceDefinition, string directory) {
        string work=Path.GetDirectoryName(model);
        CheckModalFiles(model,modelHash,components);
        CheckStoredAssemblyReferences(work,AssemblyDependencyGraph(input),true);
        AssemblyStaticDefinition definition=null;
        WithAssemblyPackage(model,input,true,(doc,warning)=>{
            var study=SelectSavedStudy(doc,input.study,input.configuration);
            VerifyAssemblyActiveCwr(study,model,cwr,cwrHash);
            definition=ReadAssemblyStaticDefinition(doc,study,input,components,sourceDefinition);
            string path=Path.Combine(directory,"definition-reopened.json");
            Write(path,definition.record);
            if (input.creation!=null) BindNewAssemblyDefinition(doc,input.creation,ReadObject(path));
            Write(Path.Combine(directory,"open-reopened.json"),new {warning});
        });
        // Read results in a clean Simulation document after enumerating saved definition COM objects.
        WithAssemblyPackage(model,input,true,(doc,warning)=>{
            var study=SelectSavedStudy(doc,input.study,input.configuration);
            VerifyAssemblyActiveCwr(study,model,cwr,cwrHash);
            var instances=ModalAssemblyInstances(doc,components,input.instances);
            ReadAssemblyRerunResults(doc,study,input,instances,definition,Path.Combine(directory,"reopened"),cwrHash);
        });
        CheckModalFiles(model,modelHash,components);
        Require(SameDigest(Hash(cwr),cwrHash),"Assembly CWR changed after close.");
    }

    static void RunAssemblyStatic(string requestPath, string directory, bool create, ref string stage) {
        string request=Path.Combine(directory,"request.json");
        File.Copy(requestPath,request);
        var input=ReadAssemblyStaticInputs(ReadObject(request));
        Require(create==(input.creation!=null),"Use create-assembly-static with an explicit create definition.");
        CheckModalFiles(input.model,input.model_hash,input.files);
        var graph=AssemblyDependencyGraph(input);
        CheckStoredAssemblyReferences(Path.GetDirectoryName(input.model),graph,false);

        stage=create ? "read approved CAD and component instances" : "read approved study and component instances";
        string sourceDefinition=Path.Combine(directory,"definition-source.json");
        WithAssemblyPackage(input.model,input,true,(doc,warning)=>{
            if (create) {
                CheckAssemblyStudyAbsent(doc,input);
                var instances=ModalAssemblyInstances(doc,input.files,input.instances);
                foreach (var face in input.creation.SelectedFaces())
                    ResolveNewAssemblyFace(doc,face);
                AssemblyStaticFaceGroups(doc,null,new ICWLoadsAndRestraints[0],input.face_groups,instances,null);
                var contact=input.creation.contact;
                Write(Path.Combine(directory,"creation-source.json"),new {target_study_present=false,input.configuration,
                    model_sha256=input.model_hash,component_instances=instances,
                    bolt_seats=input.creation.bolts.Select(bolt=>ReadApprovedBoltSeats(doc,bolt)).ToArray(),
                    contact_pair=contact==null ? null : new {source_face_id=contact.source.id,target_face_id=contact.target.id}});
                Write(Path.Combine(directory,"open-source.json"),new {warning});
                return;
            }
            var study=SelectSavedStudy(doc,input.study,input.configuration);
            var definition=ReadAssemblyStaticDefinition(doc,study,input,input.files,null);
            AssemblyStaticFaceGroups(doc,study,AssemblyStaticBoundaries(study),input.face_groups,definition.instances,null);
            Write(sourceDefinition,definition.record);
            Write(Path.Combine(directory,"open-source.json"),new {warning});
        });
        CheckModalFiles(input.model,input.model_hash,input.files);
        var approvedDefinition=create ? null : ReadObject(sourceDefinition);

        stage="persist work copy references";
        string work=Path.Combine(directory,"work");
        var components=CopyAssemblyPackage(input,work,graph,directory);
        string model=Path.Combine(work,input.ModelFile), cwr=Path.Combine(directory,input.CwrFile);
        if (create) {
            stage="create and persist the native study";
            WithAssemblyPackage(model,input,false,(doc,warning)=>{
                ModalAssemblyInstances(doc,components,input.instances);
                PrepareNewAssemblyStudy(doc,input,directory);
            });
            Require(AssemblyCwrDigest(directory,cwr,false)==null,"A result database exists before meshing the new study.");
        }
        stage="verify the copied study";
        string reboundHash=Hash(model);
        AssemblyFaceGroup[] workFaces=null;
        WithAssemblyPackage(model,input,true,(doc,warning)=>{
            var study=SelectSavedStudy(doc,input.study,input.configuration);
            var workDefinition=ReadAssemblyStaticDefinition(doc,study,input,components,approvedDefinition);
            string workDefinitionPath=Path.Combine(directory,"definition-work.json");
            Write(workDefinitionPath,workDefinition.record);
            if (create) {
                approvedDefinition=ReadObject(workDefinitionPath);
                BindNewAssemblyDefinition(doc,input.creation,approvedDefinition);
            }
            workFaces=AssemblyStaticFaceGroups(doc,study,AssemblyStaticBoundaries(study),input.face_groups,workDefinition.instances,null);
            Write(Path.Combine(directory,"open-work.json"),new {warning});
        });
        CheckModalFiles(model,reboundHash,components);
        var savedReferences=CheckStoredAssemblyReferences(work,graph,true);

        SolveAssemblyPackage(input,model,cwr,directory,components,
            doc=>SelectSavedStudy(doc,input.study,input.configuration),solvedHash=>{
            // The solver's study/result COM objects are no longer used once the CAD is saved.
            // Persist the handoff before closing so a new adapter can finish if session cleanup fails.
            string modelHash=Hash(model);
            CheckModalFiles(model,modelHash,components);
            Require(SameDigest(AssemblyCwrDigest(directory,cwr,true),solvedHash),"CWR changed during native save.");
            Write(Path.Combine(directory,"cad.json"),new {source_model_sha256=input.model_hash,model_sha256=modelHash,
                component_sha256=components,saved_references=savedReferences,work_faces=workFaces});
            string receipt=Path.Combine(directory,AssemblySolveReceipt);
            // Solver scratch files (such as .DSP) may disappear as the native document closes.
            var durable=new[]{"request.json","cad.json","mesh.json","mesh-basis.json","save-mesh.json",
                "save.json","solver-start.json","solver.json","definition-work.json",input.CwrFile,
                create ? "creation-source.json" : "definition-source.json","work/"+input.ModelFile}
                .Concat(components.Keys.Select(file=>"work/"+file));
            Write(receipt,new {schema=AssemblySolveSchema,native_adapter_process_id=Process.GetCurrentProcess().Id,
                files=AssemblyInventory(new Bundle(directory),durable)});
            Console.WriteLine(Json.Serialize(new {receipt,sha256=Hash(receipt),cwr,cwr_sha256=solvedHash,
                native_solver_invoked=true,native_reopen_succeeded=false}));
        },ref stage);
    }

    static void SolveAssemblyPackage(AssemblyStaticInputs input, string model, string cwr, string directory,
            Dictionary<string,string> components, Func<IModelDoc2,ICWStudy> selectStudy, Action<string> persistSolved,
            ref string stage) {
        // Keep definition enumeration out of the writable solver document.
        string nativeStage="open the approved solve copy";
        try {
            WithAssemblyPackage(model,input,false,(doc,warning)=>{
                var study=selectStudy(doc);
                var options=study.StaticStudyOptions;
                ModalAssemblyInstances(doc,components,input.instances);
                Write(Path.Combine(directory,"open-solve.json"),new {warning});
                nativeStage="create mesh";
                options.ResultFolder=directory;
                Require(SameModalPath(options.ResultFolder,directory),"Cannot bind the new assembly result folder.");
                Require(AssemblyCwrDigest(directory,cwr,false)==null,"A CWR was present before assembly meshing.");
                var mesh=MeshSavedAssembly(study,input,directory);
                var createdHash=AssemblyCwrDigest(directory,cwr,false);
                Write(Path.Combine(directory,"mesh.json"),new {mesh.code,input.scale,mesh.nodes,mesh.elements,mesh.failed,
                    mesh.mesher,mesh.quality,mesh.size_m,mesh.tolerance_m,mesh.curvature_min_m,mesh.curvature_max_m,
                    mesh_only_cwr_sha256=createdHash});
                Check(mesh.code,"Create assembly mesh");
                Require(!mesh.failed && mesh.nodes>0 && mesh.elements>0 && mesh.quality==(int)swsMeshQuality_e.swsMeshQualityHigh,
                    "Native assembly mesh is empty or incompatible.");
                var settled=study.Mesh;
                var basis=ReadObject(Path.Combine(directory,"mesh-basis.json"));
                bool standard=mesh.mesher==(int)swsMesherType_e.swsMesherTypeStandard;
                Require(mesh.mesher==Number(basis["mesher"],"saved mesher") &&
                    settled.MeshControlCount==Number(basis["controls"],"saved mesh controls") && settled.Unit==MeshMetres &&
                    Close(mesh.size_m,standard ? settled.ElementSize : settled.MaxElementSize) &&
                    Close(mesh.tolerance_m,standard ? settled.Tolerance : settled.MinElementSize),
                    "Native mesh settings differ from the submitted assembly mesh level.");
                SaveAssemblyStaticCopy(doc,Path.Combine(directory,"save-mesh.json"));
                string meshHash=AssemblyCwrDigest(directory,cwr,false);
                Require(createdHash==null ? meshHash==null : SameDigest(createdHash,meshHash),
                    "The mesh-stage CWR changed during persistence.");

                nativeStage="run native static analysis";
                var started=DateTime.UtcNow;
                int solverOption=options.SolverType;
                string swVersion=sw.RevisionNumber(), simulationVersion=sim.VersionNumber;
                Write(Path.Combine(directory,"solver-start.json"),new {started_utc=started.ToString("o"),
                    mesh_only_cwr_sha256=meshHash,solver_option_before_analysis=solverOption});
                int resultCode=study.RunAnalysis();
                var finished=DateTime.UtcNow;
                string outputHash=File.Exists(cwr) ? Hash(cwr) : null;
                Write(Path.Combine(directory,"solver.json"),new {code=resultCode,
                    code_name=((swsRunAnalysisError_e)resultCode).ToString(),sw_version=swVersion,simulation_version=simulationVersion,
                    started_utc=started.ToString("o"),finished_utc=finished.ToString("o"),solver_option_before_analysis=solverOption,
                    actual_listing_solver=ActualListingSolver(Path.Combine(directory,SolverListingPath(cwr))),
                    mesh_only_cwr_sha256=meshHash,solved_cwr_sha256=outputHash});
                ArchiveSolverLogs(directory,true);
                Check(resultCode,"Run native assembly study");
                string solvedHash=AssemblyCwrDigest(directory,cwr,true);
                Require(SameDigest(solvedHash,outputHash),"CWR changed after successful native analysis.");
                Require(meshHash==null || !SameDigest(solvedHash,meshHash),"CWR still contains the mesh-stage bytes.");

                nativeStage="save native results and record the disk handoff";
                SaveAssemblyStaticCopy(doc,Path.Combine(directory,"save.json"));
                persistSolved(solvedHash);
                nativeStage="close the solved assembly package";
            });
        } catch {
            stage=nativeStage;
            throw;
        }
    }

    static void RequireExternalAssemblyReplay(Bundle bundle, string directory) {
        Require(!SameModalPath(bundle.root,directory) &&
            !Path.GetFullPath(directory).StartsWith(bundle.root+Path.DirectorySeparatorChar,StringComparison.OrdinalIgnoreCase),
            "Use a replay directory outside the native run.");
    }

    static void CompleteAssemblyStatic(Dictionary<string,object> request, string directory, ref string stage) {
        Keys(request,"solve_receipt solve_receipt_sha256 approved_request");
        string file=TextField(request,"solve_receipt"), approved=TextField(request,"approved_request");
        Require(Path.IsPathRooted(file) && Path.IsPathRooted(approved) &&
            string.Equals(Path.GetFileName(file),AssemblySolveReceipt,StringComparison.OrdinalIgnoreCase),
            "Provide the absolute solve receipt and approved request paths.");
        var bundle=new Bundle(Path.GetDirectoryName(file));
        RequireExternalAssemblyReplay(bundle,directory);
        string manifest=bundle.Local(AssemblyStaticManifest);
        Require(!File.Exists(manifest),"This assembly is already sealed. Reopen using the manifest request.");
        string receiptHash=TextField(request,"solve_receipt_sha256");
        var receipt=ReadAssemblySolveReceipt(bundle,receiptHash);
        int process=Process.GetCurrentProcess().Id;
        Require(Number(receipt["native_adapter_process_id"],"solve adapter process ID")!=process,
            "The saved native solve must be reopened by a separate adapter process.");
        var job=VerifyAssemblyStaticJob(bundle,approved,true);
        var input=job.input;
        Require(SameDigest(AssemblyCwrDigest(bundle.root,job.cwr,true),job.cwr_hash),
            "The run no longer contains only the solved CWR bound to the receipt.");

        stage="independently reopen the saved native solve";
        ReopenAssemblyStatic(input,job.model,job.model_hash,job.cwr,job.cwr_hash,job.components,job.definition,directory);
        CheckModalFiles(input.model,input.model_hash,input.files);
        string reopened=Path.Combine(directory,"reopened");
        var result=ReadObject(Path.Combine(reopened,"result.json"));
        stage="check force and moment balance";
        CheckAssemblyBalance(result,input);
        var status=new {schema=AssemblyStaticSchema,solve_receipt_sha256=receiptHash,model_sha256=job.model_hash,
            cwr_sha256=job.cwr_hash,study=input.study,configuration=input.configuration,native_adapter_process_id=process,
            native_solver_invoked=false,reopen_matched=true};

        stage="seal assembly static evidence";
        string published=bundle.Local("reopened");
        if (!Directory.Exists(published)) {
            // Keep an incomplete publication outside the package and publish the reopen directory at once.
            string staging=Path.Combine(Path.GetDirectoryName(bundle.root),".assembly-reopen-"+Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(staging);
            try {
                foreach (string path in Directory.EnumerateFiles(reopened))
                    File.Copy(path,Path.Combine(staging,Path.GetFileName(path)));
                foreach (string name in new[]{"definition-reopened.json","open-reopened.json"})
                    File.Copy(Path.Combine(directory,name),Path.Combine(staging,name));
                Write(Path.Combine(staging,"verification.json"),status);
                Directory.Move(staging,published);
            } finally {
                if (Directory.Exists(staging)) Directory.Delete(staging,true);
            }
        }
        Require(SameJson(result,ReadObject(Path.Combine(published,"result.json"))),
            "Independent native readback differs from the published reopen.");
        var completeBundle=new Bundle(bundle.root);
        var inventory=new {schema=AssemblyStaticSchema,files=AssemblyInventory(completeBundle,AssemblyRunFiles(completeBundle,completeBundle.root))};
        VerifyAssemblyStaticManifest(ObjectAt(Json.DeserializeObject(Json.Serialize(inventory)),"assembly manifest"),
            new Bundle(bundle.root),approved);
        Write(manifest,inventory);
        Write(Path.Combine(directory,"verification.json"),status);
        Console.WriteLine(Json.Serialize(new {study=input.study,configuration=input.configuration,
            manifest,sha256=Hash(manifest),cwr=job.cwr,cwr_sha256=job.cwr_hash,solve_receipt_sha256=receiptHash,
            reopen_matched=true}));
    }

    static void ReplayAssemblyStatic(string requestPath, string directory, ref string stage) {
        string archived=Path.Combine(directory,"request.json");
        File.Copy(requestPath,archived);
        var request=ReadObject(archived);
        if (request.ContainsKey("solve_receipt")) {
            CompleteAssemblyStatic(request,directory,ref stage);
            return;
        }
        Keys(request,"manifest manifest_sha256 approved_request");
        string file=TextField(request,"manifest"), approved=TextField(request,"approved_request");
        Require(Path.IsPathRooted(file) && Path.IsPathRooted(approved) &&
            string.Equals(Path.GetFileName(file),AssemblyStaticManifest,StringComparison.OrdinalIgnoreCase),
            "Provide the absolute assembly manifest and approved request paths.");
        var bundle=new Bundle(Path.GetDirectoryName(file));
        RequireExternalAssemblyReplay(bundle,directory);
        var manifest=ReadPinned(file,TextField(request,"manifest_sha256"));
        var verified=VerifyAssemblyStaticManifest(manifest,bundle,approved);
        stage="reopen the independently verified assembly";
        ReopenAssemblyStatic(verified.input,verified.model,verified.model_hash,verified.cwr,verified.cwr_hash,
            verified.components,verified.definition,directory);
        var observed=ReadObject(Path.Combine(directory,"reopened/result.json"));
        if (verified.input.creation!=null && verified.input.creation.contact!=null &&
            !ObjectAt(Field(verified.reopened,"local_contact"),"archived contact").ContainsKey("binding"))
            ObjectAt(Field(observed,"local_contact"),"reopened contact").Remove("binding");
        Require(SameJson(verified.reopened,observed),
            "Independent native readback differs from sealed results.");
        Write(Path.Combine(directory,"verification.json"),new {schema=manifest["schema"],native_adapter_process_id=Process.GetCurrentProcess().Id,
            manifest_sha256=TextField(request,"manifest_sha256"),model_sha256=verified.model_hash,cwr_sha256=verified.cwr_hash,
            study=verified.input.study,configuration=verified.input.configuration,reopen_matched=true,native_solver_invoked=false});
    }

    static partial void RunAssemblyStaticAction(string action, string path, string directory, ref bool handled) {
        if (action!="rerun-assembly-static" && action!="reopen-assembly-static" &&
            action!="create-assembly-static" && action!="inspect-assembly-cad" && action!="read-mixed-assembly-static" &&
            action!="rerun-mixed-assembly-static" && action!="read-edge-weld-static" && action!="create-edge-weld-static") return;
        handled=true;
        string stage="read approved request";
        try {
            if (action=="inspect-assembly-cad") InspectAssemblyCad(path,directory);
            else if (action=="read-mixed-assembly-static") {
                stage="reopen the pinned mixed assembly study";
                ReadMixedAssemblyStatic(path,directory);
            }
            else if (action=="rerun-mixed-assembly-static") RerunMixedAssemblyStatic(path,directory,ref stage);
            else if (action=="create-edge-weld-static") CreateAssemblyEdgeWeld(path,directory,ref stage);
            else if (action=="read-edge-weld-static") {
                stage="reopen saved weld faces, edges and force results";
                ReadEdgeWeldStatic(path,directory);
            }
            else if (action=="reopen-assembly-static") ReplayAssemblyStatic(path,directory,ref stage);
            else RunAssemblyStatic(path,directory,action=="create-assembly-static",ref stage);
        } catch (Exception error) {
            string failure=stage=="close the solved assembly package" ? "close-failure.json" : "failure.json";
            Write(Path.Combine(directory,failure),new {stage,error.Message,error.HResult});
            throw;
        }
    }
}
