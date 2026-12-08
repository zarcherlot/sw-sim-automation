using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using SolidWorks.Interop.cosworks;
using SolidWorks.Interop.sldworks;

public partial class StaticRunner {
    sealed class NativeTriangleTables {
        public int nodes, elements, element_slots, native_stride;
        public string nodes_sha256, elements_sha256;
    }

    static ICWStudy SelectSavedShellBuckling(IModelDoc2 doc, string name, string configuration) {
        var manager = sim.ActiveDoc.StudyManager;
        int buckling = (int)swsAnalysisStudyType_e.swsAnalysisStudyTypeBuckling;
        var indices = Enumerable.Range(0, manager.StudyCount).Where(index => {
            var study = manager.GetStudy(index);
            return study.Name == name && study.ConfigurationName == configuration && study.AnalysisType == buckling;
        }).ToArray();
        Require(indices.Length == 1, "Expected exactly one saved buckling study by name and configuration.");
        Require(doc.ConfigurationManager.ActiveConfiguration.Name == configuration || doc.ShowConfiguration2(configuration),
            "Cannot activate the saved buckling configuration.");
        manager = sim.ActiveDoc.StudyManager;
        manager.ActiveStudy = indices[0];
        var selected = manager.GetStudy(manager.ActiveStudy);
        Require(selected.Name == name && selected.ConfigurationName == configuration && selected.AnalysisType == buckling &&
            (selected.MeshType == (int)swsMeshType_e.swsMeshTypeMidSurface ||
             selected.MeshType == (int)swsMeshType_e.swsMeshTypeSurfaces), "Expected the saved shell buckling study.");
        return selected;
    }

    static object BucklingCylinder(IModelDoc2 doc, ICWShell shell) {
        if (shell.EntityCount != 1) return null;
        var face = shell.GetEntityAt(0) as IFace2;
        if (face == null) return null;
        var surface = face.IGetSurface();
        if (!surface.IsCylinder()) return null;
        var cylinder = Numbers(surface.CylinderParams);
        Require(cylinder.Length == 7 && cylinder.All(Finite) && cylinder[6] > 0,"Invalid saved cylinder.");
        return new {
            axis_point_m = cylinder.Take(3).ToArray(),
            axis = cylinder.Skip(3).Take(3).ToArray(), radius_m = cylinder[6],
            edges = ((Array)face.GetEdges()).Cast<IEdge>().Select(edge=>DescribeShellSelection(doc,edge)).ToArray()
        };
    }

    static object ShellBucklingDefinition(IModelDoc2 doc, ICWStudy study, object cylinder) {
        var shell = SingleScenarioShell(study);
        var options = study.BucklingStudyOptions;
        var manager = study.LoadsAndRestraintsManager;
        var coordinateSystems = new List<object>();
        for (int i = 0; i < manager.Count; i++) {
            int code;
            var entry = manager.GetLoadsAndRestraints(i,out code);
            Check(code,"Read saved buckling load");
            if (entry.State != 0 || entry.Type != (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce) continue;
            object system = ((ICWForce)entry).GetCoordinateSystem();
            coordinateSystems.Add(new { entry.Name, custom_coordinate_system = system != null });
        }
        var material = new {
            kind = "shell", shell.Name, shell.State, shell.Formulation, shell.ShellThickness, shell.ShellUnit,
            shell.ShellOffsetOption, shell.ShellOffsetValue,
            entities = Enumerable.Range(0,shell.EntityCount)
                .Select(i => DescribeShellSelection(doc,shell.GetEntityAt(i))).ToArray(),
            material = ModalMaterial(shell.GetShellMaterial())
        };
        return new {
            study = study.Name, configuration = study.ConfigurationName, analysis_type = study.AnalysisType,
            mesh_type = study.MeshType, mesh_quality = study.Mesh.Quality, materials = new[] {material},
            solid_geometry = Bodies(doc).Select(body => body.Name).ToArray(),
            options = new {options.UseSoftSpring2,options.ThermalResults,options.CheckFlowPressure2,
                options.BucklingModes,options.ExtractPositiveBucklingFactorsOnly},
            boundaries = ModalBoundaries(doc,study,true,cylinder == null), force_coordinate_systems = coordinateSystems.ToArray(),
            cylindrical_midsurface = cylinder,
            contact_sets = cylinder == null ? (int?)null : study.ContactManager.ContactSetCount
        };
    }

    static NativeTriangleTables ExportNativeTriangleTables(ICWMesh mesh, string directory) {
        // Read the mesh metadata first. A separate reopen process makes the bulk mesh calls last.
        int nodeCount = mesh.NodeCount, elementCount = mesh.ElementCount, quality = mesh.Quality;
        Require(nodeCount > 0 && elementCount > 0 &&
            (quality == (int)swsMeshQuality_e.swsMeshQualityDraft || quality == (int)swsMeshQuality_e.swsMeshQualityHigh),
            "Expected Draft or High native triangles with positive mesh counts.");
        var nodes = ArchiveShellRows(mesh.GetNodes(),4);
        var elements = ArchiveShellRows(mesh.GetElements(),16);
        var ids = new HashSet<int>(nodes.Select(row => PositiveMeshIndex(row[0])));
        Require(nodes.Length == nodeCount && ids.Count == nodeCount && elements.Length == elementCount &&
            elements.Select(row => PositiveMeshIndex(row[0])).Distinct().Count() == elementCount,
            "Native triangle table counts or IDs differ.");
        bool quadratic = elements.All(row => row.Skip(4).Take(3).All(value => value > 0));
        Require(quadratic || elements.All(row => row.Skip(4).Take(3).All(value => value <= 0)),
            "Mixed or incomplete midside connectivity in a native triangle table.");
        Require(quadratic == (quality == (int)swsMeshQuality_e.swsMeshQualityHigh),
            "Native midside connectivity disagrees with the saved mesh quality code.");
        int slots = quadratic ? 6 : 3;
        var connectivity = elements.Select(row => row.Take(slots+1).ToArray()).ToArray();
        Require(connectivity.All(row => row.Skip(1).Select(PositiveMeshIndex).Distinct().Count() == slots &&
            row.Skip(1).All(n => ids.Contains(PositiveMeshIndex(n)))), "Triangle connectivity contains invalid node IDs.");
        Directory.CreateDirectory(directory);
        string nodeDigest = ArchiveShellCsv(directory,"nodes.csv","id,x_m,y_m,z_m",nodes);
        string elementDigest = ArchiveShellCsv(directory,"elements.csv",
            "id," + string.Join(",",Enumerable.Range(1,slots).Select(i => "n"+i)),connectivity);
        // Do not use the recomputed quality diagnostics in connectivity comparisons.
        ArchiveShellCsv(directory,"elements-native.csv",
            "id," + string.Join(",",Enumerable.Range(1,15).Select(i => "c"+i)),elements);
        return new NativeTriangleTables {nodes = nodeCount,elements = elementCount,element_slots = slots,native_stride = 16,
            nodes_sha256 = nodeDigest,elements_sha256 = elementDigest};
    }

    static string CloseBucklingCopy(string directory, string title, bool owned) {
        string closeError = null;
        if (owned) {
            try { sw.CloseDoc(title); }
            catch (COMException error) { closeError = error.ToString(); }
        }
        Write(Path.Combine(directory,"close.json"),new {close_error = closeError});
        return closeError;
    }

    static void ExportShellBucklingMesh(string requestPath, string directory) {
        string requestFile = Path.Combine(directory,"request.json");
        File.Copy(requestPath,requestFile);
        var request = ReadObject(requestFile);
        Keys(request,"model model_sha256 study configuration mesh_scale","nominal_mesh_mm");
        string source = Path.GetFullPath(TextField(request,"model")), sourceHash = TextField(request,"model_sha256");
        string name = TextField(request,"study"), config = TextField(request,"configuration");
        var scale = Number(request["mesh_scale"],"mesh_scale");
        Require(Finite(scale) && scale > 0 && SameDigest(Hash(source),sourceHash),"Wrong CAD digest or mesh scale.");
        string model = Path.Combine(directory,"buckling_"+Guid.NewGuid().ToString("N").Substring(0,8)+".sldprt");
        string definition = Path.Combine(directory,"definition.json"), cwr;
        File.Copy(source,model);
        File.SetAttributes(model,FileAttributes.Normal);
        bool owned;
        var doc = OpenPart(model,false,out owned);
        string title = doc.GetTitle();
        string closeError = null, stage = "select-study";
        string swVersion = null, simulationVersion = null;
        string savedModelHash = null, savedCwrHash = null;
        NativeTriangleTables tables;
        try {
            Require(owned,"The buckling work copy must be newly opened.");
            var study = SelectSavedShellBuckling(doc,name,config);
            var options = study.BucklingStudyOptions;
            swVersion = sw.RevisionNumber();
            simulationVersion = sim.VersionNumber;
            options.ResultFolder = directory;
            string active = Path.GetFullPath(options.ResultFolder);
            Require(string.Equals(active,directory,StringComparison.OrdinalIgnoreCase),"Buckling result folder differs.");
            stage = "read-definition";
            var cylinder = BucklingCylinder(doc,SingleScenarioShell(study));
            // The curved shell geometry and load selections are available before meshing.
            // Avoid entity-to-node or definition calls after reading the bulk curved-shell tables.
            if (cylinder != null) Write(definition,ShellBucklingDefinition(doc,study,cylinder));
            stage = "mesh";
            var mesh = RemeshArchivedShell(study,request,scale,directory);
            Write(Path.Combine(directory,"mesh.json"),mesh);
            Check(mesh.code,"Create saved shell buckling mesh");
            Require(!mesh.failed && mesh.nodes > 0 && mesh.elements > 0,"No usable native shell buckling mesh.");
            Require(study.Results == null,"A fresh mesh-only work copy unexpectedly has native result fields.");
            if (cylinder == null) {
                stage = "read-meshed-planar-definition";
                Write(definition,ShellBucklingDefinition(doc,study,null));
            }
            stage = "save";
            cwr = Directory.GetFiles(directory,"*.cwr").Single();
            VerifyStudyCwr(BoundStudyCwr(active,model,name,cwr),cwr,Hash(cwr));
            int error = 0, warnings = 0;
            Require(doc.Save3(1,ref error,ref warnings) && error == 0,"Could not save the shell buckling work copy.");
            Write(Path.Combine(directory,"save.json"),new {error,warnings});
            savedModelHash = Hash(model);
            savedCwrHash = Hash(cwr);
            stage = "export-bulk-mesh";
            tables = ExportNativeTriangleTables(study.Mesh,Path.Combine(directory,"mesh-live"));
            Write(Path.Combine(directory,"reopen-request.json"),new {
                model,model_sha256 = savedModelHash,cwr,cwr_sha256 = savedCwrHash,study = name,configuration = config,
                tables.nodes_sha256,tables.elements_sha256
            });
        } catch (COMException error) {
            Write(Path.Combine(directory,"interop-failure.json"),new {stage,hresult = error.ErrorCode,error = error.ToString()});
            throw;
        } finally {
            closeError = CloseBucklingCopy(directory,title,owned);
        }
        Require(closeError == null,"Preserve the saved buckling files and use the separate reopen action after reconnecting.");
        Require(SameDigest(Hash(model),savedModelHash) && SameDigest(Hash(cwr),savedCwrHash),"Saved CAD or CWR changed on close.");
        Require(SameDigest(Hash(source),sourceHash),"Approved CAD changed during export.");
        Write(Path.Combine(directory,"shell-buckling-export.json"),new {
            schema = "saved-shell-buckling-export/1",study = name,configuration = config,mesh_scale = scale,
            source_sha256 = sourceHash,model = Path.GetFileName(model),model_sha256 = savedModelHash,
            cwr = Path.GetFileName(cwr),cwr_sha256 = savedCwrHash,definition_sha256 = Hash(definition),
            native_solver_invoked = false,solidworks_version = swVersion,simulation_version = simulationVersion,
            mesh = tables
        });
    }

    static double PlateMaterial(ICWMaterial material, string property) {
        bool curve;
        double value=material.GetPropertyByName2((int)swsUnitSystem_e.swsUnitSystemSI,property,out curve);
        Require(!curve && Finite(value),"Plate projection requires a constant material property: "+property);
        return value;
    }

    static void ReadPlateBoundaries(string requestPath, string directory) {
        string frozen=Path.Combine(directory,"request.json");
        File.Copy(requestPath,frozen);
        var request=ReadObject(frozen);
        Keys(request,"model model_sha256 cwr cwr_sha256 study configuration analysis");
        string model=TextField(request,"model"), cwr=TextField(request,"cwr");
        string modelHash=TextField(request,"model_sha256"), cwrHash=TextField(request,"cwr_sha256");
        Require(Path.IsPathRooted(model) && Path.IsPathRooted(cwr) &&
                SameDigest(Hash(model),modelHash) && SameDigest(Hash(cwr),cwrHash),"Plate inputs must be absolute and match their digests.");
        string name=TextField(request,"study"), config=TextField(request,"configuration"), analysis=TextField(request,"analysis");
        Require(analysis=="static" || analysis=="modal_transient","Plate boundary analysis is static or modal_transient.");
        bool owned;
        var doc=OpenPart(model,true,out owned);
        object binding;
        try {
            Require(owned,"Plate boundary readback requires a closed saved part.");
            int kind=analysis=="static"?(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeStatic:(int)swsAnalysisStudyType_e.swsAnalysisStudyTypeDynamic;
            var study=SelectStudyByIdentity(doc,kind,name,config);
            Require(study.MeshType==(int)swsMeshType_e.swsMeshTypeSurfaces ||
                    study.MeshType==(int)swsMeshType_e.swsMeshTypeMidSurface,"Plate boundary readback requires a pure shell mesh.");
            string resultFolder;
            if (analysis=="static") {
                var opt=study.StaticStudyOptions;
                Require(!opt.LargeDisplacement2 && !opt.UseSoftSpring2 && !opt.UseInertialRelief2 &&
                        !opt.CheckFlowPressure2 && opt.ThermalResults==0,"Expected the small-displacement plate reference.");
                resultFolder=opt.ResultFolder;
            } else {
                Require(study.DynamicAnalysisSubType==(int)swsDynamicAnalysisSubType_e.swsDynamicAnalysisSubTypeTransient,
                        "Expected a modal time history study.");
                var opt=study.DynamicStudyOptions;
                bool softSpring,deadLoad;
                string preloadedStudy;
                double multiplier;
                Check(opt.GetUseSoftSpring3(out softSpring),"Read saved modal soft spring option");
                Check(opt.GetTimeHistoryDeadLoadOptions2(out deadLoad,out preloadedStudy,out multiplier),"Read saved modal preload option");
                Require(!softSpring && !deadLoad,"Plate projection requires no soft springs or preload.");
                Check(opt.GetResultFolderPath2(out resultFolder),"Read saved dynamic result folder");
            }
            string active=BoundStudyCwr(resultFolder,model,name,cwr);
            VerifyStudyCwr(active,cwr,cwrHash);
            var shell=SingleScenarioShell(study);
            var material=shell.GetShellMaterial();
            Require(material!=null && material.ModelType==(int)swsMaterialModelType_e.swsMaterialModelTypeLinearElasticIsotropic &&
                    shell.ShellOffsetOption==(int)swsShellOffsetOption_e.swsShellOffsetOption_Middle,
                    "Expected a centered isotropic shell.");
            double factor=shell.ShellUnit==0?0.001:shell.ShellUnit==1?0.01:shell.ShellUnit==2?1:
                          shell.ShellUnit==3?0.0254:shell.ShellUnit==4?0.3048:double.NaN;
            double thickness=shell.ShellThickness*factor;
            Require(Finite(thickness) && thickness>0,"Unsupported shell thickness or length unit.");
            var contact=study.ContactManager;
            int overrides=Enumerable.Range(0,contact.ContactComponentCount)
                .Count(index=>!contact.GetContactComponentAt(index).GlobalContact2);
            var profile=new {shell_count=1,centered=true,homogeneous_isotropic=true,
                young_Pa=PlateMaterial(material,"EX"),poisson=PlateMaterial(material,"NUXY"),
                density_kg_m3=PlateMaterial(material,"DENS"),thickness_m=thickness,
                contact_sets=contact.ContactSetCount,component_contact_overrides=overrides};
            string selections=Path.Combine(directory,"selections.json");
            Write(selections,new {boundaries=ModalBoundaries(doc,study,true)});
            var tables=ExportNativeTriangleTables(study.Mesh,directory);
            Require(tables.element_slots==6,"Expected saved Tri6 plate connectivity.");
            Write(Path.Combine(directory,"mesh-receipt.json"),tables);
            VerifyStudyCwr(active,cwr,cwrHash);
            binding=new {schema="saved-plate-boundary/1",study=study.Name,study.ConfigurationName,analysis,
                         model_sha256=modelHash,cwr_sha256=cwrHash,saved_plate=profile,
                         mesh=tables,selections_sha256=Hash(selections)};
        } finally { if(owned) sw.CloseDoc(doc.GetTitle()); }
        Require(SameDigest(Hash(model),modelHash)&&SameDigest(Hash(cwr),cwrHash),"Saved plate input changed.");
        Write(Path.Combine(directory,"plate-binding.json"),binding);
    }

    static void ReopenShellBucklingMesh(string requestPath, string directory) {
        string requestFile = Path.Combine(directory,"request.json");
        File.Copy(requestPath,requestFile);
        var request = ReadObject(requestFile);
        Keys(request,"model model_sha256 cwr cwr_sha256 study configuration nodes_sha256 elements_sha256","");
        string model = Path.GetFullPath(TextField(request,"model")), cwr = Path.GetFullPath(TextField(request,"cwr"));
        string modelHash = TextField(request,"model_sha256"), cwrHash = TextField(request,"cwr_sha256");
        string name = TextField(request,"study"), config = TextField(request,"configuration");
        Require(SameDigest(Hash(model),modelHash) && SameDigest(Hash(cwr),cwrHash),"Wrong saved CAD or CWR digest.");
        bool owned;
        var doc = OpenPart(model,true,out owned);
        string title = doc.GetTitle();
        string closeError = null, stage = "verify-binding";
        NativeTriangleTables tables;
        try {
            Require(owned,"Reopen requires a closed work copy.");
            var study = SelectSavedShellBuckling(doc,name,config);
            string active = BoundStudyCwr(study.BucklingStudyOptions.ResultFolder,model,name,cwr);
            Require(string.Equals(active,cwr,StringComparison.OrdinalIgnoreCase),"Reopened study uses a different CWR path.");
            VerifyStudyCwr(active,cwr,cwrHash);
            Require(study.Results == null,"Expected a mesh-only native CWR.");
            Write(Path.Combine(directory,"identity.json"),new {
                study = name,configuration = config,analysis_type = study.AnalysisType,mesh_type = study.MeshType,
                model_sha256 = modelHash,cwr_sha256 = cwrHash,native_results_present = false
            });
            Console.WriteLine("Reading mesh-only buckling CWR, after study and result binding checks.");
            stage = "export-bulk-mesh";
            tables = ExportNativeTriangleTables(study.Mesh,Path.Combine(directory,"mesh-reopened"));
        } catch (COMException error) {
            Write(Path.Combine(directory,"interop-failure.json"),new {stage,hresult = error.ErrorCode,error = error.ToString()});
            throw;
        } finally {
            closeError = CloseBucklingCopy(directory,title,owned);
        }
        Require(closeError == null,"SOLIDWORKS closed unexpectedly. Preserve this directory and reopen in a fresh process.");
        Require(SameDigest(Hash(model),modelHash) && SameDigest(Hash(cwr),cwrHash),"Saved CAD or CWR changed on reconnect.");
        Require(SameDigest(tables.nodes_sha256,TextField(request,"nodes_sha256")) &&
            SameDigest(tables.elements_sha256,TextField(request,"elements_sha256")),"Live and reopened shell tables differ.");
        Write(Path.Combine(directory,"shell-buckling-reopen.json"),new {
            schema = "saved-shell-buckling-reopen/1",study = name,configuration = config,model,model_sha256 = modelHash,
            cwr,cwr_sha256 = cwrHash,native_results_present = false,mesh = tables
        });
    }
}
