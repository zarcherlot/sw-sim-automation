using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text.RegularExpressions;

public partial class StaticRunner {
    // Compare only the English, SI, single-load-case listing associated with this CWR.
    sealed class PrintedPeak {
        public int node;
        public string token;
    }

    enum ReactionBlock { None, CaseOne, GlobalRequestedNodes, Columns }

    sealed class PrintedReactionTotal {
        public int load_case = 1;
        public string coordinate_frame = "model_global", scope = "requested_nodes";
        public double[] force_N, nodal_couples_Nm;
    }

    sealed class SolverListing {
        public bool si, ambiguous;
        public string sha256;
        public PrintedReactionTotal reactionTotal;
        public readonly Dictionary<string,int> flags=new Dictionary<string,int>();
        public readonly Dictionary<string,PrintedPeak> peaks=new Dictionary<string,PrintedPeak>();

        public bool SingleStaticCase {
            get {
                int cases, mode;
                return si && !ambiguous && flags.TryGetValue("NLCASE",out cases) && cases==1 &&
                    (!flags.TryGetValue("MODEX",out mode) || mode==0) && flags.ContainsKey("NUMNP") && flags.ContainsKey("NUME");
            }
        }

        public bool TryPeak(string channel,out PrintedPeak peak) {
            return peaks.TryGetValue(channel,out peak) && peak.token!=null;
        }
    }

    static string SolverListingPath(string cwr) {
        return "solver-logs/"+Path.GetFileNameWithoutExtension(cwr)+".OUT";
    }

    static double LastPrintedUnit(string token) {
        var pieces=token.ToUpperInvariant().Replace('D','E').Split('E');
        int exponent=pieces.Length==1 ? 0 : int.Parse(pieces[1],CultureInfo.InvariantCulture);
        int point=pieces[0].IndexOf('.');
        int decimals=point<0 ? 0 : pieces[0].Length-point-1;
        return Math.Pow(10.0,exponent-decimals);
    }

    static double PrintedValue(PrintedPeak peak) {
        return double.Parse(peak.token.Replace('D','E'),CultureInfo.InvariantCulture);
    }

    static double PrintedWindow(PrintedPeak peak,double actual) {
        // The result API exports a float. Allow half a printed digit and its float roundoff.
        return 0.5*LastPrintedUnit(peak.token)+Math.Abs(actual)*5.960464477539063e-8;
    }

    static bool CheckPrintedPeak(PrintedPeak peak,Dictionary<string,object> reading,double toSI,string channel) {
        return CheckPrintedPeak(peak,Number(Field(reading,"value"),channel),
            Number(Field(reading,"node"),channel+" node"),toSI,channel);
    }

    static bool CheckPrintedPeak(PrintedPeak peak,double value,double node,double toSI,string channel) {
        double printed=PrintedValue(peak);
        double actual=value*toSI;
        Require(Finite(printed) && Finite(actual) && Math.Abs(printed-actual)<=PrintedWindow(peak,actual),
            "Native solver listing disagrees with "+channel+" at printed precision.");
        return peak.node==node;
    }

    static PrintedReactionTotal ReadPrintedReactionTotal(string line, string prefix) {
        var tokens = line.Substring(prefix.Length).Split((char[])null, StringSplitOptions.RemoveEmptyEntries);
        if (tokens.Length != 6) return null;
        var values = new double[6];
        for (int i = 0; i < values.Length; i++) {
            if (!double.TryParse(tokens[i].Replace('D','E'), NumberStyles.Float, CultureInfo.InvariantCulture,
                                 out values[i]) || !Finite(values[i])) return null;
        }
        return new PrintedReactionTotal {
            force_N = new[] {values[0], values[1], values[2]},
            nodal_couples_Nm = new[] {values[3], values[4], values[5]}
        };
    }

    static SolverListing ReadSolverListing(string path,string expectedDigest=null) {
        var listing=new SolverListing();
        var control=new Regex(@"\((NUMNP|NUME|NLCASE|MODEX|FISOL|IGRAV|ITHERM|ISOFT)\)\s*=\s*(\d+)\s*$");
        var stress=new Regex(@"^MAXIMUM NODAL VON MISES STRESS & ERROR ESTIMATE FOR LOAD CASE\s+1$");
        var node=new Regex(@"^NODE\s+(\d+)$");
        var max=new Regex(@"^MAX\.\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[ED][+-]?\d+)?)$");
        var reactionHeading = new Regex(@"^R E A C T I O N\s+F O R C E\s+F O R\s+LOAD\s+CASE\s+NO\.\s+1$");
        var reactionNodes = new Regex(@"^NODE\s+CSYS\s+FX\s+FY\s+FZ\s+MX\s+MY\s+MZ$");
        var reactionScope = new Regex(@"^FOR REQUESTED\s+\(GLOBAL CARTESIAN COORD\. SYSTEM\)$");
        var reactionColumns = new Regex(@"^NODES\s+FX\s+FY\s+FZ\s+MX\s+MY\s+MZ$");
        const string totalPrefix = "TOTAL REACT.";
        var reactionBlock = ReactionBlock.None;
        int reactionTotals = 0;
        PrintedPeak current=null;
        using(var stream=File.OpenRead(path)) {
            using(var hash=System.Security.Cryptography.SHA256.Create())
                listing.sha256=BitConverter.ToString(hash.ComputeHash(stream)).Replace("-","").ToLowerInvariant();
            Require(expectedDigest==null || SameDigest(listing.sha256,expectedDigest),"Solver listing changed.");
            stream.Position=0;
            using(var reader=new StreamReader(stream)) {
                string line;
                while((line=reader.ReadLine())!=null) {
                    line=line.Trim().ToUpperInvariant();
                    if(line.Contains("INTERNATIONAL SYSTEM OF UNITS, SI")) listing.si=true;
                    if (reactionHeading.IsMatch(line)) reactionBlock = ReactionBlock.CaseOne;
                    else if (reactionBlock == ReactionBlock.CaseOne && reactionScope.IsMatch(line))
                        reactionBlock = ReactionBlock.GlobalRequestedNodes;
                    else if (reactionBlock == ReactionBlock.GlobalRequestedNodes && reactionColumns.IsMatch(line))
                        reactionBlock = ReactionBlock.Columns;
                    else if (reactionBlock == ReactionBlock.Columns && line.StartsWith(totalPrefix, StringComparison.Ordinal))
                        listing.reactionTotal = ++reactionTotals == 1 ? ReadPrintedReactionTotal(line, totalPrefix) : null;
                    else if (reactionBlock != ReactionBlock.None && line.Length > 0 && line.Trim('*').Length > 0 &&
                             !(reactionBlock == ReactionBlock.CaseOne && reactionNodes.IsMatch(line)) &&
                             !(reactionBlock == ReactionBlock.Columns && char.IsDigit(line[0])))
                        reactionBlock = ReactionBlock.None;
                    var flag=control.Match(line);
                    if(flag.Success) {
                        string key=flag.Groups[1].Value;
                        int observed=int.Parse(flag.Groups[2].Value,CultureInfo.InvariantCulture), previous;
                        listing.ambiguous|=listing.flags.TryGetValue(key,out previous) && previous!=observed;
                        listing.flags[key]=observed;
                    }
                    if(line=="MAXIMUM RESULTANT DISPLACEMENT" || stress.IsMatch(line)) {
                        string channel=line=="MAXIMUM RESULTANT DISPLACEMENT" ? "URES" : "VON";
                        listing.ambiguous|=listing.peaks.ContainsKey(channel);
                        current=new PrintedPeak();
                        listing.peaks[channel]=current;
                    } else if(current!=null && line.Length>0 && line.Trim('*').Length>0) {
                        var id=node.Match(line);
                        var value=max.Match(line);
                        if(id.Success && current.node==0) current.node=int.Parse(id.Groups[1].Value,CultureInfo.InvariantCulture);
                        else {
                            if(value.Success && current.node>0) current.token=value.Groups[1].Value;
                            current=null;
                        }
                    }
                }
            }
        }
        return listing;
    }

    static object CheckSavedListing(string path,string relative,string digest,Dictionary<string,object> mesh,
                                    Dictionary<string,object> readings,int? requiredSolver,bool checkedRemoteLoad,bool shell) {
        if(digest==null) {
            Require(!requiredSolver.HasValue && !checkedRemoteLoad,
                    "Missing solver listing for the requested equation solver or remote-load evidence.");
            return new {status="not_recorded"};
        }
        var listing=ReadSolverListing(path,digest);
        var flags=listing.flags;
        PrintedPeak u,s=null;
        int actual;
        Require(!requiredSolver.HasValue || (flags.TryGetValue("FISOL",out actual) && actual==requiredSolver.Value),
            "Actual FISOL differs from the requested equation_solver.");
        if(!listing.SingleStaticCase || !listing.TryPeak("URES",out u) || (!shell && !listing.TryPeak("VON",out s))) {
            Require(!checkedRemoteLoad,"Remote-load evidence requires a supported single-case SI solver listing.");
            return new {status="unsupported_listing",file=relative,flags};
        }
        var nodeDelta=flags["NUMNP"]-Number(Field(mesh,"nodes"),"nodes");
        var elementDelta=flags["NUME"]-Number(Field(mesh,"elements"),"elements");
        bool remoteIncrement=checkedRemoteLoad && nodeDelta==1 && elementDelta==1;
        Require((nodeDelta==0 && elementDelta==0) || remoteIncrement,"Native solver listing mesh counts disagree.");
        bool uNode=CheckPrintedPeak(u,ObjectAt(Field(readings,"ures_max_mm"),"URES"),0.001,"URES");
        // Verify shell stress against the archived top and bottom tables.
        if (shell) return new {status="shell_displacement_matched",file=relative,flags,ures_m=u.token,ures_node=u.node,
            ures_node_matched=uNode,reaction_total=listing.reactionTotal};
        bool sNode=CheckPrintedPeak(s,ObjectAt(Field(readings,"von_nodal_max_MPa"),"VON"),1e6,"VON");
        // Tied peaks may legitimately resolve to different nodes in the two output channels.
        return new {status=uNode && sNode ? "matched" : "values_agree_nodes_differ",file=relative,flags,
            mesh_count_basis=remoteIncrement ? "single_remote_load_solver_system" : "finite_element_mesh",
            extra_nodes=nodeDelta,extra_elements=elementDelta, ures_m=u.token,ures_node=u.node,ures_node_matched=uNode,von_Pa=s.token,von_node=s.node,von_node_matched=sNode};
    }
}
