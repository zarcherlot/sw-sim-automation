using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using SolidWorks.Interop.cosworks;

public partial class StaticRunner {
    public sealed class ShellArchiveKey {
        public string model, model_sha256, cwr, cwr_sha256, request_sha256, study, configuration;
        public int nodes, elements, mesh_type;
    }

    sealed class ShellEndDisplacement {
        public int node;
        public double[] xyz_m, u_mm, u_longitudinal_gravity_transverse_mm;
        public double along_gravity_mm, resultant_mm;
    }

    static double[] LocalShellDisplacement(double[] u, double[][] basis) {
        if (basis==null) return null;
        return basis.Select(axis => axis[0]*u[0] + axis[1]*u[1] + axis[2]*u[2]).ToArray();
    }

    static ShellEndDisplacement GlobalShellVector(ICWMesh mesh, double[] field, int index, double along, double[][] basis) {
        int node=(int)field[index];
        double x,y,z;
        Check(mesh.GetNodeLocation(node,out x,out y,out z), "Locate directional shell extremum");
        var displacement=new[]{field[index+1],field[index+2],field[index+3]};
        return new ShellEndDisplacement {node=node,xyz_m=new[]{x,y,z},u_mm=displacement,
            along_gravity_mm=along,resultant_mm=Norm(displacement),
            u_longitudinal_gravity_transverse_mm=LocalShellDisplacement(displacement,basis)};
    }

    static int ReadShellProfile(string path, string output, Dictionary<string,object> fields, string recordHash, bool checkListing) {
        var key = Json.ConvertToType<ShellArchiveKey>(fields);
        var previous = ObjectAt(fields["reopened"], "reopened");
        string directory = Path.GetDirectoryName(path);
        string requestPath = Path.Combine(directory, "request.json");
        string model = Path.Combine(directory, Path.GetFileName(key.model));
        string cwr = Path.Combine(directory, Path.GetFileName(key.cwr));
        Require(SameDigest(Hash(requestPath), key.request_sha256) && SameDigest(Hash(model), key.model_sha256),
                "Shell request or model fingerprint differs.");
        var request = Json.Deserialize<ShellRequest>(File.ReadAllText(requestPath));
        double g = Norm(request.gravity_m_s2);
        Require(g > 0, "Invalid frozen shell gravity.");
        var direction = request.gravity_m_s2.Select(v => v/g).ToArray();
        double[][] basis=null;
        if (request.free_edge_ids==null) {
            Require(request.end_band_mm>0,"Invalid frozen end band.");
            var longitudinal = new double[3];
            longitudinal[Axis(request.axis)] = Math.Sign(request.free_mm-request.fixed_mm);
            var transverse = new[] {longitudinal[1]*direction[2]-longitudinal[2]*direction[1],
                longitudinal[2]*direction[0]-longitudinal[0]*direction[2],
                longitudinal[0]*direction[1]-longitudinal[1]*direction[0]};
            basis=new[]{longitudinal,direction,transverse};
        }
        Require(sw.GetOpenDocumentByName(model) == null, "Close the shell work copy before reading the archived result.");
        string previousTitle = sw.IActiveDoc2 == null ? null : sw.IActiveDoc2.GetTitle();
        bool owned;
        var doc = OpenPart(model, true, out owned);
        try {
            Require(request.configuration==null || key.configuration==request.configuration,
                    "Frozen shell request and recorded configuration differ.");
            if(key.configuration!=null) ActivateShellConfiguration(doc,key.configuration);
            var manager = sim.ActiveDoc.StudyManager;
            Require(owned && manager.StudyCount == 1, "Expected one study in the independently reopened shell model.");
            manager.ActiveStudy = 0;
            var study = manager.GetStudy(0);
            Require(study.Name == key.study && study.AnalysisType == 0 && study.MeshType == key.mesh_type
                    && study.ConfigurationName == doc.ConfigurationManager.ActiveConfiguration.Name
                    && study.Mesh.NodeCount == key.nodes && study.Mesh.ElementCount == key.elements,
                    "Reopened shell study, configuration or mesh differs.");
            string activeCwr = BoundStudyCwr(study.StaticStudyOptions.ResultFolder, model, study.Name, cwr);
            VerifyStudyCwr(activeCwr, cwr, key.cwr_sha256);
            var body=OneSheet(doc);
            string method;
            var tips=GravityRegionNodes(study.Mesh,ShellMeshNodes(study.Mesh),doc,body,request,false,out method);
            var rows = new List<ShellEndDisplacement>();
            int error;
            var u = Numbers(study.Results.GetTranslationalDisplacement(1,null,0,out error));
            Check(error, "Read shell displacements in mm");
            Require(u.Length == 5*key.nodes, "Expected one displacement vector per archived mesh node.");
            var seen = new HashSet<int>();
            double peak = -1;
            int peakNode = -1, lowerIndex = -1, upperIndex = -1;
            double lower = double.PositiveInfinity, upper = double.NegativeInfinity;
            for (int i=0; i<u.Length; i+=5) {
                int node = (int)u[i];
                double ux=u[i+1], uy=u[i+2], uz=u[i+3];
                double resultant = Math.Sqrt(ux*ux + uy*uy + uz*uz);
                Require(node > 0 && seen.Add(node) && Finite(resultant), "Duplicate or invalid shell displacement vector.");
                double along = ux*direction[0]+uy*direction[1]+uz*direction[2];
                if (along < lower) { lower=along; lowerIndex=i; }
                if (along > upper) { upper=along; upperIndex=i; }
                if (resultant > peak) { peak = resultant; peakNode = node; }
                double[] xyz;
                if (!tips.TryGetValue(node,out xyz)) continue;
                var displacement=new[]{ux,uy,uz};
                rows.Add(new ShellEndDisplacement {node=node, xyz_m=xyz, u_mm=displacement,
                    u_longitudinal_gravity_transverse_mm=LocalShellDisplacement(displacement,basis),
                    along_gravity_mm=along, resultant_mm=resultant});
            }
            Require(rows.Count > 0 && rows.Count == tips.Count
                    && rows.Count == (int)Number(previous["tip_nodes"], "tip_nodes"), "Incomplete free-end nodal field.");
            rows.Sort((a,b) => a.node.CompareTo(b.node));
            var lowest = rows.OrderBy(row => row.along_gravity_mm).First();
            var highest = rows.OrderByDescending(row => row.along_gravity_mm).First();
            Require(Close(highest.along_gravity_mm, Number(previous["tip_along_gravity_mm"], "tip_along_gravity_mm")),
                    "Free-end displacement differs from the archived solve.");
            double x,y,z;
            Check(study.Mesh.GetNodeLocation(peakNode,out x,out y,out z), "Locate global URES peak");
            VerifyStudyCwr(activeCwr, cwr, key.cwr_sha256);
            Require(SameDigest(Hash(requestPath), key.request_sha256) && SameDigest(Hash(path), recordHash)
                    && SameDigest(Hash(model), key.model_sha256), "The archived shell evidence changed during readback.");
            var globalPeak=new SavedMaximum {node=peakNode,value=peak,xyz_m=new[]{x,y,z}};
            var summary = new {record_sha256=recordHash, cwr_sha256=key.cwr_sha256, model_sha256=key.model_sha256,
                study=study.Name, configuration=study.ConfigurationName, static_step=1,
                nodes=key.nodes, elements=key.elements, coordinates="global m", displacement="global mm",
                gravity_unit_vector=direction, free_end_coordinate_mm=basis==null?(double?)null:request.free_mm, axis=request.axis,
                free_edge_ids=request.free_edge_ids,
                direction_basis_global=basis==null?null:new {longitudinal=basis[0],gravity=direction,longitudinal_cross_gravity=basis[2]},
                free_end_node_method=method, free_end_node_count=rows.Count, free_end_min_along_gravity=lowest, free_end_max_along_gravity=highest,
                global_min_along_gravity=GlobalShellVector(study.Mesh,u,lowerIndex,lower,basis),
                global_max_along_gravity=GlobalShellVector(study.Mesh,u,upperIndex,upper,basis),
                global_resultant_mm=globalPeak, free_end_nodes=rows};
            Write(Path.Combine(output, "profile.json"), summary);
            Console.WriteLine("Reopened " + key.nodes + " shell nodes; wrote " + rows.Count + " free-end vectors.");
            return checkListing ? WriteLevelListing(output, cwr, recordHash, key.model_sha256, key.cwr_sha256,
                study.Name, study.ConfigurationName, key.nodes, key.elements, globalPeak, null) : 0;
        } finally {
            if (owned) sw.CloseDoc(doc.GetTitle());
            if (previousTitle != null) {
                int errors=0; sw.ActivateDoc3(previousTitle,false,0,ref errors);
            }
        }
    }
}
