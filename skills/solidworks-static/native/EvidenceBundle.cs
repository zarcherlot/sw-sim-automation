using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;

public partial class StaticRunner {
    class Fingerprint {
        public long bytes;
        public string sha256;
    }
    class Bundle {
        public readonly string root;
        public readonly SortedDictionary<string,Fingerprint> files = new SortedDictionary<string,Fingerprint>(StringComparer.Ordinal);
        public Bundle(string directory) {
            root=Path.GetFullPath(directory);
            if(root.Length>Path.GetPathRoot(root).Length) root=root.TrimEnd(Path.DirectorySeparatorChar);
            Require(Directory.Exists(root),"Missing run directory: "+root);
        }
        public string Relative(string path) {
            string full=Path.GetFullPath(path), prefix=root.TrimEnd(Path.DirectorySeparatorChar)+Path.DirectorySeparatorChar;
            Require(full.StartsWith(prefix,StringComparison.OrdinalIgnoreCase),"Outside run directory: "+path);
            return full.Substring(prefix.Length).Replace('\\','/');
        }
        public string Local(string relative) {
            Require(!string.IsNullOrEmpty(relative) && !Path.IsPathRooted(relative) &&
                relative.Split('/').All(p=>p.Length>0 && p!="." && p!=".." && p.IndexOfAny(Path.GetInvalidFileNameChars())<0),
                "Invalid run-relative path: "+relative);
            var path=root;
            foreach (var part in relative.Split('/')) {
                path=Path.Combine(path,part);
                if (File.Exists(path) || Directory.Exists(path))
                    Require((File.GetAttributes(path)&FileAttributes.ReparsePoint)==0,"Linked evidence: "+relative);
            }
            return path;
        }
        // Hash and decode the same open file. Large native binaries are streamed.
        public string Attach(string relative, bool readText=false) {
            string path=Local(relative);
            using(var f=File.OpenRead(path))
            using(var h=SHA256.Create()) {
                var fp=new Fingerprint {bytes=f.Length,sha256=BitConverter.ToString(h.ComputeHash(f)).Replace("-","").ToLowerInvariant()};
                files.Add(relative,fp);
                if(!readText) return null;
                f.Position=0;
                using(var reader=new StreamReader(f,Encoding.UTF8,true)) return reader.ReadToEnd();
            }
        }
        public Dictionary<string,object> ReadRecord(string relative) {
            return ObjectAt(Json.DeserializeObject(Attach(relative,true)),relative);
        }
    }
}
