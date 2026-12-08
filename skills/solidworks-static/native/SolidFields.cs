using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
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

    sealed class FixedFaceReactionReading {
        public string status = "measured", scope = "union of fixed-face mesh nodes", frame = "model_global";
        public int fixed_nodes;
        public double[] force_N, moment_about_global_origin_Nm;
    }

    sealed class SolidNodalWrench {
        public readonly double[] force_N = new double[3], moment_about_global_origin_Nm = new double[3];
    }

    static double[] ReadSolidNodalReactionData(ICWStudy study) {
        int error;
        var raw = study.Results.GetReactionForcesAndMoments(1, null, (int)swsUnit_e.swsUnitSI, out error);
        Check(error, "Read whole-model nodal reactions");
        var data = Numbers(raw);
        Require(data.Length > 0 && data.Length % 9 == 0, "Unexpected nodal reaction table.");
        return data;
    }

    static SolidNodalWrench ReadSolidNodalWrench(ICWStudy study, Dictionary<int, double[]> positions,
                                                IEnumerable<int> supportNodes, bool allowOtherNodes) {
        return SumSolidNodalWrench(ReadSolidNodalReactionData(study), positions, supportNodes, allowOtherNodes);
    }

    static SolidNodalWrench SumSolidNodalWrench(double[] data, Dictionary<int, double[]> positions,
                                               IEnumerable<int> supportNodes, bool allowOtherNodes) {
        var seen = new HashSet<int>();
        var wrench = new SolidNodalWrench();
        for (int i = 0; i < data.Length; i += 9) {
            int id = PositiveMeshIndex(data[i]);
            double[] point;
            if (!positions.TryGetValue(id, out point)) {
                Require(allowOtherNodes, "Native reaction refers to a node outside the mesh.");
                continue;
            }
            Require(seen.Add(id), "Duplicate node reaction.");
            var nodalForce = new[] { data[i + 1], data[i + 2], data[i + 3] };
            var armMoment = BendingCross(point, nodalForce);
            for (int axis = 0; axis < 3; axis++) {
                wrench.force_N[axis] += nodalForce[axis];
                wrench.moment_about_global_origin_Nm[axis] += armMoment[axis] + data[i + 5 + axis];
            }
        }
        Require(supportNodes.All(seen.Contains) && wrench.force_N.All(Finite) && wrench.moment_about_global_origin_Nm.All(Finite),
            "Incomplete or nonfinite support reactions.");
        return wrench;
    }

    static object ReadFixedFaceNodeReactions(ICWStudy study) {
        var nodes = FixedFaceNodes(study);
        if (nodes == null) return new { status = "unsupported_fixed_selection" };
        if (nodes.Count == 0) return new { status = "no_fixed_face_nodes" };
        var wrench = ReadSolidNodalWrench(study, nodes, nodes.Keys, true);
        return new FixedFaceReactionReading { fixed_nodes = nodes.Count, force_N = wrench.force_N,
            moment_about_global_origin_Nm = wrench.moment_about_global_origin_Nm };
    }

    sealed class FaceForceLoading {
        public readonly double[] force_N = new double[3], moment_Nm = new double[3];
        public readonly List<object> loads = new List<object>();
        public double max_force_N;
    }

    static FaceForceLoading ReadFaceForceLoading(IModelDoc2 doc, ICWStudy study, ICWStaticStudyOptions options,
                                                FreeBodyRequest freeBody = null) {
        Require(!options.UseSoftSpring2 && options.CheckFlowPressure == 0 &&
                options.ThermalResults == (int)swsThermalOption_e.swsThermalOption_InputTemperature &&
                study.ContactManager.ContactSetCount == 0 && study.ContactManager.ContactComponentCount == 0,
                "Face-force equilibrium requires a study without soft springs, contact or transferred loads.");
        if (freeBody == null)
            Require(!options.UseInertialRelief2, "Fixed-face equilibrium requires inertia relief to be off.");
        else
            Require(options.UseInertialRelief2 && !options.UseInPlaneEffect2, "Free-body equilibrium requires native inertia relief without in-plane stiffening.");
        int code;
        var solids = study.SolidManager;
        Require(solids.ComponentCount == 1, "Face-force equilibrium requires a single solid.");
        var component = solids.GetComponentAt(0, out code);
        Check(code, "Read simulation component for equilibrium");
        Require(component.SolidBodyCount == 1, "Face-force equilibrium requires a single solid.");

        var applied = new FaceForceLoading();
        IFeature basis = null;
        IFace2 firstFace = null;
        var manager = study.LoadsAndRestraintsManager;
        if (freeBody != null)
            Require(manager.Count == 2, "Free-body equilibrium requires exactly two force features and zero fixtures.");
        for (int i = 0; i < manager.Count; i++) {
            var item = manager.GetLoadsAndRestraints(i, out code);
            Check(code, "Read equilibrium boundary " + i);
            // The saved load/fixture State reports zero for active features.
            int state = item.State;
            Require(state == 0, "Unsupported suppression status on " + item.Name + ": " + state);
            if (item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint) {
                Require(freeBody == null, "Free-body equilibrium requires zero fixtures.");
                Require(((ICWRestraint)item).RestraintType == (int)swsRestraintType_e.swsRestraintTypeFixed,
                        "Face-force equilibrium requires fixed face supports: " + item.Name);
                continue;
            }
            Require(item.Type == (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeForce,
                    "Unsupported load or connector for face-force equilibrium: " + item.Name);
            if (basis == null && ((ICWForce)item).ForceType == (int)swsForceType_e.swsForceTypeForceOrMoment)
                basis = GlobalXY(doc);
            var observed = ReadUniformFaceForce(item, basis);
            bool planar = observed.face.IGetSurface().IsPlane();
            double area = observed.face.GetArea();
            Require(Finite(area) && area > 0, "Invalid surface area on " + item.Name);
            var centroid = TrimmedFaceCentroid(observed.face, planar).Select(x => x / 1000).ToArray();
            var arm = freeBody == null ? centroid : centroid.Zip(freeBody.origin_m,(a,b) => a-b).ToArray();
            var moment = BendingCross(arm, observed.force_N);
            for (int axis = 0; axis < 3; axis++) {
                applied.force_N[axis] += observed.force_N[axis];
                applied.moment_Nm[axis] += moment[axis];
            }
            if (freeBody == null) {
                applied.loads.Add(new { name = item.Name, surface = planar ? "plane" : "cylinder", area_m2 = area,
                    centroid_m = centroid, observed.force_N, moment_about_global_origin_Nm = moment });
            } else {
                Require(observed.components_enabled != null && (firstFace == null || sw.IsSame(firstFace,observed.face) != 1),
                    "Free-body equilibrium requires global vector forces on two distinct faces.");
                var reference = (byte[])doc.Extension.GetPersistReference3(observed.face);
                Require(reference != null && reference.Length > 0, "Native force face reference unavailable.");
                applied.max_force_N = Math.Max(applied.max_force_N,Norm(observed.force_N));
                applied.loads.Add(new { name = item.Name, state_code = state,
                    face = new { surface = planar ? "plane" : "cylinder", persist_ref = Convert.ToBase64String(reference),
                        box_m = Numbers(observed.face.GetBox()) },
                    area_m2 = area, centroid_m = centroid, observed.force_N, observed.components_enabled,
                    moment_about_origin_Nm = moment });
                firstFace = observed.face;
            }
        }
        Require(applied.loads.Count > 0, "Face-force equilibrium requires at least one uniform face force.");
        return applied;
    }

    sealed class FreeBodyRequest {
        public string listing, listing_sha256;
        public double[] origin_m;
        public double length_m, tolerance;
    }

    static FreeBodyRequest ReadFreeBodyRequest(object raw, string cwr) {
        var data = ObjectAt(raw,"free_body_equilibrium");
        Keys(data,"moment_origin_mm balance_length_mm balance_relative_tolerance solver_listing solver_listing_sha256");
        var listing = TextField(data,"solver_listing");
        double length = Number(Field(data,"balance_length_mm"),"balance_length_mm") / 1000;
        double tolerance = Number(Field(data,"balance_relative_tolerance"),"balance_relative_tolerance");
        Require(Path.IsPathRooted(listing) && string.Equals(Path.GetFileName(listing),
            Path.GetFileNameWithoutExtension(cwr)+".OUT",StringComparison.OrdinalIgnoreCase),
            "Free-body equilibrium needs the absolute path of the CWR's original same-name OUT.");
        Require(length > 0 && tolerance > 0 && tolerance < 1,"Provide a positive balance length and a fractional balance tolerance.");
        return new FreeBodyRequest { listing = listing, listing_sha256 = TextField(data,"solver_listing_sha256"),
            origin_m = FaceForceVector(data["moment_origin_mm"],"moment_origin_mm").Select(x => x / 1000).ToArray(),
            length_m = length, tolerance = tolerance };
    }

    static double ReadFreeBodyListingValue(string text, string pattern) {
        var hits = Regex.Matches(text,pattern+@"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[ED][+-]?\d+)?)",
            RegexOptions.Multiline | RegexOptions.CultureInvariant);
        Require(hits.Count == 1, "The solver listing has no unique free-body datum for "+pattern);
        double result = double.Parse(hits[0].Groups[1].Value.Replace('D','E'),CultureInfo.InvariantCulture);
        Require(Finite(result), "Nonfinite free-body solver datum.");
        return result;
    }

    static object ReadFreeBodyEquilibrium(ICWStudy study, SavedReading saved, FaceForceLoading applied,
                                         FreeBodyRequest request, out bool passed) {
        var listing = ReadSolverListing(request.listing,request.listing_sha256);
        PrintedPeak ures = null, von = null;
        Require(listing.SingleStaticCase && listing.flags.ContainsKey("FISOL")
            && listing.flags["NUMNP"] == saved.nodes && listing.flags["NUME"] == saved.elements
            && listing.TryPeak("URES",out ures) && listing.TryPeak("VON",out von),
            "Free-body equilibrium needs the matching single-case SI solver listing, mesh and extrema.");
        bool sameUresNode = CheckPrintedPeak(ures,saved.ures_max_mm.value,saved.ures_max_mm.node,0.001,"URES");
        bool sameVonNode = CheckPrintedPeak(von,saved.von_nodal_max_MPa.value,saved.von_nodal_max_MPa.node,1e6,"VON");
        var text = File.ReadAllText(request.listing);
        Require(ReadFreeBodyListingValue(text,@"^\s*INERTIA RELIEF FLAG[^\r\n]*\(IFORMK\)\s*=") == 1,
            "The original OUT did not use native inertia relief.");
        var unbalancedForce = "XYZ".Select(axis =>
            ReadFreeBodyListingValue(text,@"Total Unbalance Force in "+axis+@" Dir\.\s*=")).ToArray();
        var unbalancedMomentAtCg = "xyz".Select(axis =>
            ReadFreeBodyListingValue(text,@"Total Unbalance Moment R"+axis+@" \(about c\.g\.\)\s*=")).ToArray();
        var centerOfGravity = "xyz".Select(axis => ReadFreeBodyListingValue(text,@"\|CG"+axis+@"[ \t]+")).ToArray();
        var inertiaAcceleration = "XYZ".Select(axis =>
            ReadFreeBodyListingValue(text,@"Counter-Balance Acceleration in "+axis+@" Dir\.\s*=")).ToArray();
        var shift = BendingCross(centerOfGravity.Zip(request.origin_m,(a,b) => a-b).ToArray(),unbalancedForce);
        var unbalancedMoment = unbalancedMomentAtCg.Zip(shift,(a,b) => a+b).ToArray();

        Require(study.Mesh.Quality == (int)swsMeshQuality_e.swsMeshQualityHigh && !study.Mesh.IsMeshFailed2,
            "Free-body equilibrium requires an available high-quality solid mesh.");
        var nativeNodes = ReadTet10NodeTable(study.Mesh);
        var nodeOffsets = Enumerable.Range(0,saved.nodes).ToDictionary(i => PositiveMeshIndex(nativeNodes[4*i]),i => 4*i);
        int code;
        var reactions = Numbers(study.Results.GetReactionForcesAndMoments(1,null,(int)swsUnit_e.swsUnitSI,out code));
        Check(code,"Read full free-body reaction table");
        Require(reactions.Length == 9*saved.nodes && reactions.All(Finite),
            "Expected one finite reaction row per mesh node.");
        var reactionForce = new double[3];
        var reactionMoment = new double[3];
        double l1Force = 0, l1Moment = 0;
        int nonzero = 0;
        for (int row = 0; row < reactions.Length; row += 9) {
            int node = PositiveMeshIndex(reactions[row]);
            int offset;
            Require(nodeOffsets.TryGetValue(node,out offset), "Missing or repeated node ID in the free-body reaction array.");
            nodeOffsets.Remove(node);
            var force = new[] { reactions[row+1],reactions[row+2],reactions[row+3] };
            var couple = new[] { reactions[row+5],reactions[row+6],reactions[row+7] };
            double forceNorm = Norm(force), coupleNorm = Norm(couple);
            if (forceNorm == 0 && coupleNorm == 0) continue;
            var arm = new[] {nativeNodes[offset+1]-request.origin_m[0],
                nativeNodes[offset+2]-request.origin_m[1],nativeNodes[offset+3]-request.origin_m[2]};
            var torque = BendingCross(arm,force).Zip(couple,(a,b) => a+b).ToArray();
            for (int i = 0; i < 3; i++) {
                reactionForce[i] += force[i];
                reactionMoment[i] += torque[i];
            }
            l1Force += forceNorm;
            l1Moment += Norm(torque);
            nonzero++;
        }
        double forceScale = applied.max_force_N, momentScale = forceScale * request.length_m;
        Require(Finite(forceScale) && forceScale > 0 && Finite(momentScale) && momentScale > 0 &&
            SameDigest(Hash(request.listing),request.listing_sha256), "Invalid load scale or changed solver listing.");
        double limit = request.tolerance;
        double cadForce = Norm(applied.force_N)/forceScale, cadMoment = Norm(applied.moment_Nm)/momentScale;
        double outForce = Norm(unbalancedForce)/forceScale, outMoment = Norm(unbalancedMoment)/momentScale;
        double cwrForce = l1Force/forceScale, cwrMoment = l1Moment/momentScale;
        passed = new[] {cadForce,cadMoment,outForce,outMoment,cwrForce,cwrMoment}.All(value => Finite(value) && value <= limit);
        return new { schema = "native-solid-free-body-equilibrium/1", static_step = 1, frame = "model_global",
            fixture_count = 0, inertial_relief = true, applied.loads,
            moment_origin_mm = request.origin_m.Select(x => x*1000).ToArray(),
            balance_relative_tolerance = limit, force_scale_N = forceScale, moment_scale_Nm = momentScale,
            applied_cad = new { applied.force_N, moment_about_origin_Nm = applied.moment_Nm,
                relative_force = cadForce, relative_moment = cadMoment },
            solver_before_relief = new { path = request.listing, sha256 = listing.sha256, solver_code = listing.flags["FISOL"],
                force_N = unbalancedForce, center_of_gravity_m = centerOfGravity, moment_about_cg_Nm = unbalancedMomentAtCg,
                moment_about_origin_Nm = unbalancedMoment, counter_balance_acceleration_m_s2 = inertiaAcceleration,
                relative_force = outForce, relative_moment = outMoment, same_ures_node = sameUresNode, same_von_node = sameVonNode },
            native_reactions = new { rows = saved.nodes, nonzero_rows = nonzero, force_N = reactionForce,
                moment_about_origin_Nm = reactionMoment, sum_force_norm_N = l1Force, sum_moment_norm_Nm = l1Moment,
                relative_sum_force_norm = cwrForce, relative_sum_moment_norm = cwrMoment },
            force_moment_checks_passed = passed };
    }

    static object FaceForceEquilibrium(FaceForceLoading applied, object fixedReactions) {
        var reaction = fixedReactions as FixedFaceReactionReading;
        Require(reaction != null, "Face-force equilibrium needs complete fixed-face node reactions.");
        var forceResidual = applied.force_N.Zip(reaction.force_N, (f, r) => f + r).ToArray();
        var momentResidual = applied.moment_Nm.Zip(reaction.moment_about_global_origin_Nm, (m, r) => m + r).ToArray();
        double forceNorm = Norm(forceResidual), momentNorm = Norm(momentResidual);
        Require(Finite(forceNorm) && Finite(momentNorm), "Nonfinite face-force equilibrium residual.");
        return new { static_step = 1, frame = "model_global", applied.loads,
            applied_force_N = applied.force_N, applied_moment_about_global_origin_Nm = applied.moment_Nm,
            fixed_face_node_reactions = reaction, force_residual_N = forceResidual, force_residual_norm_N = forceNorm,
            moment_residual_about_global_origin_Nm = momentResidual, moment_residual_norm_Nm = momentNorm };
    }

    static void WriteDisplacementMesh(ICWMesh mesh, double[] displacements, string directory) {
        Require(mesh.Quality == (int)swsMeshQuality_e.swsMeshQualityHigh, "Displacement mesh export requires Tet10.");
        var nodes = Path.Combine(directory, "nodes.csv");
        var elements = Path.Combine(directory, "tet10.csv");
        var field = Path.Combine(directory, "displacements.csv");
        ExportTet10Tables(mesh, ReadTet10NodeTable(mesh), nodes, elements);
        using (var writer = new StreamWriter(field)) {
            writer.WriteLine("id,ux_mm,uy_mm,uz_mm");
            for (int i = 0; i < displacements.Length; i += 5)
                writer.WriteLine(string.Format(CultureInfo.InvariantCulture, "{0},{1:R},{2:R},{3:R}",
                    PositiveMeshIndex(displacements[i]), displacements[i+1], displacements[i+2], displacements[i+3]));
        }
        Write(Path.Combine(directory, "displacement-mesh.json"), new { schema = "native-solid-displacement-mesh/1",
            static_step = 1, nodes = mesh.NodeCount, elements = mesh.ElementCount,
            files = new[] { nodes, elements, field }.Select(file => new { path = Path.GetFileName(file),
                sha256 = Hash(file) }).ToArray() });
    }

    static double[] ReadSolidNodalDisplacementData(ICWStudy study) {
        int error;
        var raw = study.Results.GetTranslationalDisplacement(1, null,
            (int)swsLinearUnit_e.swsLinearUnitMillimeters, out error);
        Check(error, "Read whole-model nodal displacement vectors");
        var data = Numbers(raw);
        Require(data.Length == 5 * study.Mesh.NodeCount && data.All(Finite), "Incomplete whole-model displacement table.");
        return data;
    }

    static object ReadSolidNodalDisplacements(ICWStudy study, SavedMaximum nativePeak, string exportDirectory) {
        var data = ReadSolidNodalDisplacementData(study);
        int nodes = study.Mesh.NodeCount;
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
        if (exportDirectory != null) WriteDisplacementMesh(study.Mesh, data, exportDirectory);
        string fixedStatus = fixedNodes == null ? "unsupported_fixed_selection" :
            fixedSeen == 0 ? "no_fixed_face_nodes" : "measured";
        return new { static_step = 1, frame = "model_global", nodes, peak_node = nativePeak.node,
            peak_vector_mm = peakVector, max_displacement_from_xyz_mm = peak, native_ures_mm = nativePeak.value,
            comparison_tolerance_mm = comparisonTolerance, fixed_face_status = fixedStatus, fixed_nodes = fixedSeen,
            max_fixed_displacement_mm = fixedSeen > 0 ? (double?)fixedPeak : null };
    }

    // Cartesian columns in the native GetStress nodal table, after the node ID.
    static readonly string[] SolidStressComponents = { "SX", "SY", "SZ", "TXY", "TXZ", "TYZ" };

    static string[] RequestedSolidStressComponents(Dictionary<string, object> request) {
        object value;
        if (!request.TryGetValue("stress_components", out value)) return null;
        var list = value as System.Collections.IList;
        Require(list != null, "stress_components must be an array.");
        var names = list.Cast<object>().Select(item => item as string).ToArray();
        Require(names.Length > 0 && names.Distinct().Count() == names.Length && names.All(SolidStressComponents.Contains),
            "Specify distinct stress_components from SX, SY, SZ, TXY, TXZ, TYZ.");
        return names;
    }

    static double[][] ReadSolidNodalStressComponents(ICWStudy study, string[] components,
                                                     out Dictionary<string, object> extrema) {
        const int mpa = (int)swsStrengthUnit_e.swsStrengthUnitNewtonPerSquareMillimeter;
        const int coordinateWidth = 4, stressWidth = 12;
        var mesh = study.Mesh;
        int nodeCount = mesh.NodeCount;
        var coordinates = ReadTet10NodeTable(mesh);
        var results = study.Results;
        int error;
        var raw = results.GetStress(0, 1, null, mpa, out error);
        Check(error, "Read whole-model nodal stress tensor");
        var stress = Numbers(raw);
        Require(stress.Length == stressWidth * nodeCount && stress.All(Finite), "Incomplete nodal stress table.");
        var offsets = Enumerable.Range(0, nodeCount).ToDictionary(
            index => PositiveMeshIndex(stress[stressWidth * index]), index => stressWidth * index);
        var columns = components.Select(component => Array.IndexOf(SolidStressComponents, component) + 1).ToArray();
        var rows = new Dictionary<int, double[]>(nodeCount);
        for (int start = 0; start < coordinates.Length; start += coordinateWidth) {
            int node = PositiveMeshIndex(coordinates[start]);
            int offset;
            Require(offsets.TryGetValue(node, out offset), "Nodal stress IDs differ from the mesh.");
            var row = new double[coordinateWidth + columns.Length];
            Array.Copy(coordinates, start, row, 0, coordinateWidth);
            for (int column = 0; column < columns.Length; column++)
                row[coordinateWidth + column] = stress[offset + columns[column]];
            rows.Add(node, row);
        }
        extrema = new Dictionary<string, object>();
        for (int column = 0; column < components.Length; column++) {
            string name = components[column];
            int valueAt = coordinateWidth + column;
            var component = (swsStressComponent_e)Enum.Parse(typeof(swsStressComponent_e), "swsStressComponent" + name);
            var peak = results.GetMinMaxStress((int)component, 0, 1, null, mpa, out error);
            Check(error, "Read nodal stress extrema for " + name);
            var native = Numbers(peak);
            Require(native.Length == 4 && native.All(Finite), "Invalid native extrema for " + name);
            int low = PositiveMeshIndex(native[0]), high = PositiveMeshIndex(native[2]);
            Require(rows.ContainsKey(low) && rows.ContainsKey(high), "Native stress extrema IDs differ from the mesh.");
            double tolerance = Math.Max(1e-9, 5e-6 * Math.Max(Math.Abs(native[1]), Math.Abs(native[3])));
            Require(Math.Abs(rows[low][valueAt] - native[1]) <= tolerance &&
                    Math.Abs(rows[high][valueAt] - native[3]) <= tolerance &&
                    Math.Abs(rows.Values.Min(row => row[valueAt]) - native[1]) <= tolerance &&
                    Math.Abs(rows.Values.Max(row => row[valueAt]) - native[3]) <= tolerance,
                    "Nodal table does not reproduce the native extrema for " + name + ".");
            extrema.Add(name, new {
                minimum = new { node = low, value = native[1], xyz_m = rows[low].Skip(1).Take(3).ToArray() },
                maximum = new { node = high, value = native[3], xyz_m = rows[high].Skip(1).Take(3).ToArray() },
                comparison_tolerance_MPa = tolerance
            });
        }
        return rows.OrderBy(entry => entry.Key).Select(entry => entry.Value).ToArray();
    }

    static object WriteSolidNodalStressTable(string dir, string[] components, double[][] rows) {
        const string name = "stress-components.csv";
        var path = Path.Combine(dir, name);
        using (var writer = new StreamWriter(path)) {
            writer.WriteLine("node,x_m,y_m,z_m," + string.Join(",", components.Select(x => x + "_MPa")));
            foreach (var row in rows)
                writer.WriteLine(string.Join(",", row.Select(x => x.ToString("R", CultureInfo.InvariantCulture))));
        }
        return new { path = name, sha256 = Hash(path) };
    }


    // Exact first and second area moments of a planar annulus with circular (possibly split) trims.
    static double RingRadius(ILoop2 loop, double[] center, double[] normal) {
        var edges = ((Array)loop.GetEdges()).Cast<IEdge>().ToArray();
        Require(edges.Length > 0, "Empty annular boundary loop.");
        double radius = 0, length = 0;
        foreach (var edge in edges) {
            var curve = edge.IGetCurve();
            Require(curve != null && curve.IsCircle(), "End-moment check requires circular trim edges.");
            var p = Numbers(curve.CircleParams);
            Require(p.Length == 7 && p.All(Finite) && p[6] > 0, "Invalid circle parameters.");
            if (radius == 0) radius = p[6];
            Require(Math.Abs(radius-p[6]) <= 1e-10 + 1e-8*radius &&
                VectorDifference(center,p.Take(3).ToArray()) <= 1e-9 + 1e-7*radius &&
                Math.Abs(Math.Abs(FaceForceDot(normal,p.Skip(3).Take(3).ToArray()))-1) < 1e-8,
                "End-moment check requires concentric circles in the selected plane.");
            var trim = edge.GetCurveParams3();
            length += curve.GetLength3(trim.UMinValue,trim.UMaxValue);
        }
        Require(Math.Abs(length-2*Math.PI*radius) < 1e-9 + 1e-7*length, "Trim loop is not a complete circle.");
        return radius;
    }

    sealed class AnnularEndLoad {
        public SavedPressure pressure;
        public string load_name, fixture_name;
        public double inner_radius_m, outer_radius_m, area_m2, second_moment_m4;
        public double[] center_m, outward_normal, pressure_gradient_Pa_per_m;
        public double pressure_at_center_Pa;
        public double[] inward_equation_force_N, inward_equation_moment_at_center_Nm;
    }

    static AnnularEndLoad ReadAnnularEndLoad(IModelDoc2 doc, ICWStudy study) {
        var opts = study.StaticStudyOptions;
        Require(!opts.UseSoftSpring2 && !opts.UseInertialRelief2 && !opts.UseInPlaneEffect2 &&
            !opts.CheckFlowPressure2 && opts.ThermalResults==0 && Bodies(doc).Length==1 &&
            study.ContactManager.ContactSetCount==0 && study.ContactManager.ContactComponentCount==0,
            "End-moment audit requires one small-displacement solid, fixed supports and no other loading.");
        var manager = study.LoadsAndRestraintsManager;
        Require(manager.Count==2, "Expected one fixed support and one annular pressure.");
        var items = Enumerable.Range(0,manager.Count).Select(i => {
            int ec;
            var entry = manager.GetLoadsAndRestraints(i,out ec);
            Check(ec,"Read end-moment boundary");
            Require(entry.State==0,"Inactive end-moment boundary");
            return entry;
        }).ToArray();
        var fixture = items.Single(i=>i.Type==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeRestraint);
        var item = items.Single(i=>i.Type==(int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypePressure);
        var load = new AnnularEndLoad { pressure=ReadSavedPressure(doc,(ICWPressure)item), load_name=item.Name, fixture_name=fixture.Name };
        var p=load.pressure;
        Require(p.pressure_type_code==(int)swsPressureType_e.swsPressureTypeNormal && p.nonuniform &&
            p.equation_coordinate_type==(int)swsCoordinateType_e.swsCoordinateTypeCartesian && Finite(p.value) && p.value>0,
            "Expected positive pressure amplitude and a signed Cartesian normal-pressure equation.");
        var selected=SavedBoundarySelections(item,null);
        Require(selected.Length==1 && selected[0] is IFace2, "Expected one pressure on the complete annular face.");
        var face=(IFace2)selected[0];
        var fixedFaces=SavedBoundarySelections(fixture,null);
        Require(((ICWRestraint)fixture).RestraintType==(int)swsRestraintType_e.swsRestraintTypeFixed &&
            fixedFaces.Length>0 && fixedFaces.All(f=>f is IFace2 && sw.IsSame(f,face)!=1), "Expected a separate fully fixed face group.");
        load.outward_normal=PlaneNormal(face);
        load.center_m=TrimmedFaceCentroid(face,true).Select(x=>x/1000).ToArray();
        var loops=((Array)face.GetLoops()).Cast<ILoop2>().ToArray();
        Require(loops.Length==2 && loops.Count(l=>l.IsOuter())==1, "Expected a planar annulus with two boundary loops.");
        load.outer_radius_m=RingRadius(loops.Single(l=>l.IsOuter()),load.center_m,load.outward_normal);
        load.inner_radius_m=RingRadius(loops.Single(l=>!l.IsOuter()),load.center_m,load.outward_normal);
        double ro=load.outer_radius_m, ri=load.inner_radius_m;
        load.area_m2=face.GetArea();
        double area=Math.PI*(ro-ri)*(ro+ri);
        Require(ro>ri && Math.Abs(load.area_m2-area)<=1e-13+1e-7*area, "Trimmed face area differs from the two circles.");
        load.second_moment_m4=area*(ro*ro+ri*ri)/4;
        var m=Regex.Match(p.equation ?? "", @"^\s*(?<k>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*\*\s*""(?<v>[xyz])""\s*$",
            RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
        Require(m.Success,"Expected a single signed coefficient times a quoted Cartesian variable.");
        double coefficient=double.Parse(m.Groups["k"].Value,CultureInfo.InvariantCulture);
        Require(Finite(coefficient) && coefficient!=0,"Invalid linear pressure coefficient.");
        int axis="xyz".IndexOf(m.Groups["v"].Value.ToLowerInvariant());
        var t=p.equation_frame_transform;
        Require(t!=null && t.Length>=13 && t.All(Finite) && Math.Abs(t[12]-1)<1e-9,"Expected an unscaled saved equation frame.");
        var basis=t.Skip(3*axis).Take(3).ToArray();
        Require(Math.Abs(Norm(basis)-1)<1e-9,"Invalid pressure equation axis.");
        bool mm=p.equation_linear_unit==(int)swsLinearUnit_e.swsLinearUnitMillimeters;
        Require((mm || p.equation_linear_unit==(int)swsLinearUnit_e.swsLinearUnitMeters) &&
            p.unit_code==(int)swsStrengthUnit_e.swsStrengthUnitPascal, "Expected saved pressure in Pa and equation lengths in mm or m.");
        double slope=p.value*coefficient*(mm?1000:1);
        Require(Finite(slope),"Nonfinite pressure slope after unit conversion.");
        load.pressure_gradient_Pa_per_m=basis.Select(x=>slope*x).ToArray();
        var fromFrame=load.center_m.Zip(t.Skip(9),(x,y)=>x-y).ToArray();
        load.pressure_at_center_Pa=FaceForceDot(load.pressure_gradient_Pa_per_m,fromFrame);
        var inward=load.outward_normal.Select(x=>-x).ToArray();
        load.inward_equation_force_N=inward.Select(x=>x*area*load.pressure_at_center_Pa).ToArray();
        // The normal part of the gradient contributes zero to g cross n.
        load.inward_equation_moment_at_center_Nm=BendingCross(load.pressure_gradient_Pa_per_m,inward)
            .Select(x=>x*load.second_moment_m4).ToArray();
        return load;
    }

    static object CheckAnnularEndMoment(AnnularEndLoad load, FixedFaceReactionReading support, object spec, out bool passed) {
        Require(support!=null,"Complete fixed-face nodal reactions are required for an end-moment audit.");
        var request=ObjectAt(spec,"annular_end_moment");
        Keys(request,"expected_moment_Nm relative_tolerance");
        var expected=FaceForceVector(request["expected_moment_Nm"],"expected_moment_Nm");
        double tol=Number(request["relative_tolerance"],"relative_tolerance"), mScale=Norm(expected);
        Require(tol>0 && tol<1 && Finite(mScale) && mScale>0,"Provide a nonzero global couple and a fractional tolerance.");
        double fScale=mScale/load.outer_radius_m;
        var force=support.force_N;
        var arm=BendingCross(load.center_m,force);
        var moment=support.moment_about_global_origin_Nm.Zip(arm,(x,y)=>x-y).ToArray();
        var f=load.inward_equation_force_N;
        var m=load.inward_equation_moment_at_center_Nm;
        double asWritten=Math.Max(Norm(force.Zip(f,(x,y)=>x+y).ToArray())/fScale,Norm(moment.Zip(m,(x,y)=>x+y).ToArray())/mScale);
        double opposite=Math.Max(VectorDifference(force,f)/fScale,VectorDifference(moment,m)/mScale);
        bool direct=asWritten<=tol, reverse=load.pressure.reverse_direction && opposite<=tol;
        // An observed reversal is only resolved if exactly one hypothesis closes against the CWR.
        int sign=direct==reverse?0:(direct?1:-1);
        var appliedMoment=sign==0?null:m.Select(x=>sign*x).ToArray();
        var appliedForce=sign==0?null:f.Select(x=>sign*x).ToArray();
        double supportMismatch=Math.Max(Norm(force)/fScale,Norm(moment.Zip(expected,(x,y)=>x+y).ToArray())/mScale);
        passed=sign!=0 && supportMismatch<=tol && Norm(appliedForce)/fScale<=tol && VectorDifference(appliedMoment,expected)/mScale<=tol;
        return new { static_step=1, frame="model_global",cad_load=load, expected_moment_Nm=expected,
            support_force_N=force,support_moment_at_center_Nm=moment,support.fixed_nodes,
            inward_equation_closure=asWritten,opposite_equation_closure=load.pressure.reverse_direction?(double?)opposite:null,
            equation_sign_resolved_from_CWR=sign,applied_force_N=appliedForce,applied_moment_at_center_Nm=appliedMoment,
            force_scale_N=fScale,moment_scale_Nm=mScale,relative_tolerance=tol,relative_support_mismatch=supportMismatch,passed };
    }

    static bool SolidFieldsFlag(Dictionary<string, object> request, string name) {
        object value;
        if (!request.TryGetValue(name, out value)) return false;
        Require(value is bool, name + " must be a boolean.");
        return (bool)value;
    }

    static object ReadCylindricalCentrifugalLoad(IModelDoc2 doc, ICWStudy study) {
        var manager = study.LoadsAndRestraintsManager;
        var loads = new List<object>();
        var types = new List<int>();
        int code;
        for (int i = 0; i < manager.Count; i++) {
            var item = manager.GetLoadsAndRestraints(i, out code);
            Check(code, "Read saved load or restraint");
            types.Add(item.Type);
            if (item.Type != (int)swsLoadsAndRestraintsType_e.swsLoadsAndRestraintsTypeCentrifugal) continue;
            int selectionType;
            var face = item.GetReferenceGeometry(out selectionType) as IFace2;
            if (face == null && item.EntityCount == 1) face = item.GetEntityAt(0, out selectionType) as IFace2;
            Require(face != null && face.IGetSurface().IsCylinder(), "Centrifugal readback expects a cylindrical reference face.");
            var cylinder = Numbers(face.IGetSurface().CylinderParams);
            var axis = cylinder.Skip(3).Take(3).ToArray();
            Require(cylinder.Length == 7 && cylinder.All(Finite) && cylinder[6] > 0 && Math.Abs(Norm(axis) - 1) < 1e-8,
                    "Invalid cylindrical axis geometry.");
            var cf = (ICWCentriFugalForce)item;
            int unit = cf.Unit;
            double speed = cf.AngularVelocity, acceleration = cf.AngularAcceleration;
            Require(Finite(speed) && Finite(acceleration), "Nonfinite centrifugal load.");
            bool si = unit == (int)swsUnitSystem_e.swsUnitSystemSI;
            loads.Add(new { name = item.Name, state_raw = item.State, unit_system_code = unit,
                unit_system = ((swsUnitSystem_e)unit).ToString(), angular_velocity_raw = speed,
                angular_acceleration_raw = acceleration, angular_velocity_rad_s = si ? (double?)speed : null,
                angular_acceleration_rad_s2 = si ? (double?)acceleration : null,
                reverse_velocity = cf.ReverseAngVelocityDirection2, reverse_acceleration = cf.ReverseAngAccelerationDirection2,
                use_time_curve = cf.UseTimeCurve2, axis_point_m = cylinder.Take(3).ToArray(), axis_direction = axis,
                cylinder_radius_m = cylinder[6], reference_selection_type = selectionType,
                reference_persist = Convert.ToBase64String((byte[])doc.Extension.GetPersistReference3(face)) });
        }
        Require(loads.Count > 0, "No saved centrifugal load was found.");
        var materials = new List<object>();
        var solids = study.SolidManager;
        for (int i = 0; i < solids.ComponentCount; i++) {
            var component = solids.GetComponentAt(i, out code); Check(code, "Read centrifugal component");
            for (int j = 0; j < component.SolidBodyCount; j++) {
                var body = component.GetSolidBodyAt(j, out code); Check(code, "Read centrifugal body");
                var material = body.GetSolidBodyMaterial();
                Require(material != null, "Centrifugal body has no study material.");
                bool curve;
                double density = material.GetPropertyByName2((int)swsUnit_e.swsUnitSI, "DENS", out curve);
                Require(Finite(density) && density > 0 && !curve, "Expected a constant positive study-body density.");
                materials.Add(new { component_index = i, body = body.SolidBodyName, material = material.MaterialName, density_kg_m3 = density });
            }
        }
        Require(materials.Count > 0, "Missing centrifugal body material.");
        return new { boundary_type_codes = types, loads, materials };
    }

    static void ReadSolidFields(string requestFile, string dir) {
        var frozen = Path.Combine(dir, "request.json");
        File.Copy(requestFile, frozen);
        var request = ReadObject(frozen);
        Keys(request, "model model_sha256 cwr cwr_sha256 study configuration",
            "check_nodal_displacements check_face_force_equilibrium export_displacement_mesh free_body_equilibrium annular_end_moment check_centrifugal_load stress_components");
        var stressComponents = RequestedSolidStressComponents(request);
        bool checkCentrifugal = SolidFieldsFlag(request, "check_centrifugal_load");
        bool exportDisplacementMesh = SolidFieldsFlag(request, "export_displacement_mesh");
        bool auditDisplacements = exportDisplacementMesh || SolidFieldsFlag(request, "check_nodal_displacements");
        bool auditEquilibrium = SolidFieldsFlag(request, "check_face_force_equilibrium");
        var model = TextField(request, "model");
        var cwr = TextField(request, "cwr");
        var modelHash = TextField(request, "model_sha256");
        var cwrHash = TextField(request, "cwr_sha256");
        var studyName = TextField(request, "study");
        var configuration = TextField(request, "configuration");
        var freeBody = request.ContainsKey("free_body_equilibrium") ? ReadFreeBodyRequest(request["free_body_equilibrium"],cwr) : null;
        Require(!auditEquilibrium || freeBody == null,"Choose fixed-face or free-body equilibrium.");
        bool annular=request.ContainsKey("annular_end_moment"), momentPassed=false;
        Require(!annular || (!auditEquilibrium && freeBody==null),"Choose the equilibrium audit for this load type.");
        Require(Path.IsPathRooted(model) && Path.IsPathRooted(cwr)
                && string.Equals(Path.GetExtension(model), ".sldprt", StringComparison.OrdinalIgnoreCase)
                && string.Equals(Path.GetExtension(cwr), ".cwr", StringComparison.OrdinalIgnoreCase)
                && SameDigest(Hash(model), modelHash) && SameDigest(Hash(cwr), cwrHash), "Expected pinned absolute SLDPRT and CWR inputs.");
        Require(sw.GetOpenDocumentByName(model) == null, "Close the saved work model for independent readback.");
        var previous = sw.IActiveDoc2 == null ? null : sw.IActiveDoc2.GetTitle();
        bool owned;
        var doc = OpenPart(model, true, out owned);
        object result, displacementAudit = null, equilibrium = null, freeBodyAudit = null, annularAudit = null;
        object centrifugalAudit = null;
        double[][] stressRows = null;
        Dictionary<string, object> stressExtrema = null;
        bool freeBodyPassed = false;
        try {
            var study = SelectSavedStudy(doc, studyName, configuration);
            var options = study.StaticStudyOptions;
            var currentCwr = Path.Combine(options.ResultFolder,
                Path.GetFileNameWithoutExtension(model) + "-" + studyName + ".CWR");
            Require(!options.LargeDisplacement2 &&
                    string.Equals(Path.GetFullPath(currentCwr), Path.GetFullPath(cwr), StringComparison.OrdinalIgnoreCase),
                    "Selected study does not refer to the approved small-displacement result database.");
            // Read study settings before field APIs load the result database.
            if (checkCentrifugal) centrifugalAudit = new { model, model_sha256 = modelHash, cwr, cwr_sha256 = cwrHash,
                study = studyName, configuration, static_step = 1, definition = ReadCylindricalCentrifugalLoad(doc, study) };
            var endLoad=annular?ReadAnnularEndLoad(doc,study):null;
            var applied = auditEquilibrium || freeBody != null ? ReadFaceForceLoading(doc, study, options, freeBody) : null;
            var saved = ReadSavedResults(study);
            if (freeBody != null)
                freeBodyAudit = ReadFreeBodyEquilibrium(study,saved,applied,freeBody,out freeBodyPassed);
            var principal = ReadSolidStress(study, swsStressComponent_e.swsStressComponentP1);
            var intensity = ReadSolidStress(study, swsStressComponent_e.swsStressComponentINT);
            Require(intensity.value >= 0, "Invalid nodal stress intensity.");
            object fixedReactions;
            try { fixedReactions = ReadFixedFaceNodeReactions(study); }
            catch (Exception ex) { fixedReactions = new { status = "read_failed", detail = ex.Message }; }
            if (annular) annularAudit=CheckAnnularEndMoment(endLoad,fixedReactions as FixedFaceReactionReading,
                request["annular_end_moment"],out momentPassed);
            if (auditDisplacements)
                displacementAudit = ReadSolidNodalDisplacements(study, saved.ures_max_mm, exportDisplacementMesh ? dir : null);
            if (stressComponents != null)
                stressRows = ReadSolidNodalStressComponents(study, stressComponents, out stressExtrema);
            if (auditEquilibrium) equilibrium = FaceForceEquilibrium(applied, fixedReactions);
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
        if (centrifugalAudit != null) Write(Path.Combine(dir, "centrifugal-load.json"), centrifugalAudit);
        if (equilibrium != null) Write(Path.Combine(dir, "face-force-equilibrium.json"), equilibrium);
        if (freeBodyAudit != null) Write(Path.Combine(dir, "free-body-equilibrium.json"), freeBodyAudit);
        if (annularAudit != null) Write(Path.Combine(dir,"annular-end-moment.json"),annularAudit);
        if (stressRows != null) {
            var csv = WriteSolidNodalStressTable(dir, stressComponents, stressRows);
            Write(Path.Combine(dir, "stress-components.json"), new {
                schema = "native-solid-stress-components/1", model, model_sha256 = modelHash,
                cwr, cwr_sha256 = cwrHash, study = studyName, configuration, static_step = 1,
                frame = "model_global", stress_recovery = "native_nodal", nodes = stressRows.Length,
                coordinate_unit = "m", unit = "MPa", components = stressComponents, extrema = stressExtrema, csv
            });
        }
        Write(Path.Combine(dir, "fields.json"), result);
        Require(freeBody == null || freeBodyPassed,"Free-body force or moment residual exceeds the requested tolerance.");
        Require(!annular || momentPassed,"Signed annular end moment differs from the request or does not close against the CWR.");
        Console.WriteLine(Json.Serialize(result));
    }
}
