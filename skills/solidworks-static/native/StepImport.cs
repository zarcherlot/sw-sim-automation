using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using SolidWorks.Interop.sldworks;
using SolidWorks.Interop.swconst;

public partial class StaticRunner {
    static int[] TransferBodyCounts(IModelDoc2 doc) {
        var part = (IPartDoc)doc;
        return new[] { 0, 1, 2 }.Select(type => {
            var items = part.GetBodies2(type, false) as Array;
            return items == null ? 0 : items.Length;
        }).ToArray();
    }

    static void ImportStepAsMultibodyPart(string input, string directory) {
        int preference = (int)swUserPreferenceIntegerValue_e.swImportNeutralAssemblyStructureMapping;
        int requested = (int)swImportNeutralAssemblyStructureMapping_e.swImportNeutralAssemblyStructureMapping_MultibodyPart;
        int previous = sw.GetUserPreferenceIntegerValue(preference);
        int active = previous;
        try {
            if (previous != requested) sw.SetUserPreferenceIntegerValue(preference, requested);
            active = sw.GetUserPreferenceIntegerValue(preference);
            Require(active == requested, "SOLIDWORKS did not accept the STEP assembly structure mapping.");
            ImportStep(input, directory);
        } finally {
            if (sw.GetUserPreferenceIntegerValue(preference) != previous)
                sw.SetUserPreferenceIntegerValue(preference, previous);
            int restored = sw.GetUserPreferenceIntegerValue(preference);
            Write(Path.Combine(directory, "import-options.json"), new {
                requested_mapping = requested, previous_mapping = previous, active_mapping = active, restored_mapping = restored
            });
            Require(restored == previous, "Could not restore the previous STEP assembly structure mapping.");
        }
    }

    // Keep the source STEP in place for 3D Interconnect links. Save a native work copy.
    static void ImportStep(string input, string directory) {
        string extension = Path.GetExtension(input);
        Require(string.Equals(extension, ".step", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(extension, ".stp", StringComparison.OrdinalIgnoreCase),
                "STEP import requires a .step or .stp file.");
        string inputHash = Hash(input);
        var previous = sw.IActiveDoc2;
        string previousTitle = previous == null ? null : previous.GetTitle();
        var openDocuments = sw.GetDocuments() as Array;
        var prior = openDocuments == null ? new IModelDoc2[0] : openDocuments.Cast<IModelDoc2>().ToArray();
        var reservedTitles = new HashSet<string>(
            prior.Select(doc => Path.GetFileNameWithoutExtension(doc.GetTitle())),
            StringComparer.OrdinalIgnoreCase);
        string stem = "imported";
        for (int suffix = 2; reservedTitles.Contains(stem); suffix++)
            stem = "imported-" + suffix.ToString(CultureInfo.InvariantCulture);
        string destination = Path.Combine(directory, stem + ".SLDPRT");
        IModelDoc2 imported = null, reopened = null;
        bool ownImport = false, ownReopen = false;
        int readErrors = 0, saveErrors = 0, saveWarnings = 0, reopenErrors = 0, reopenWarnings = 0;
        try {
            object settings = sw.GetImportFileData(input);
            imported = sw.LoadFile4(input, "r", settings, ref readErrors);
            Require(imported != null, "STEP transfer failed: " + readErrors);
            ownImport = !prior.Any(d => object.ReferenceEquals(d, imported));
            Require(ownImport, "This STEP is already open. Choose a separate input copy.");
            Require(imported.GetType() == 1, "STEP transferred as document type " + imported.GetType() +
                    "; a native part is required for this adapter.");
            int[] counts = TransferBodyCounts(imported);
            Require(counts.Any(n => n > 0), "STEP transferred without solid, sheet or wire bodies.");
            bool saved = imported.Extension.SaveAs3(destination, 0, 3, null, null,
                                                    ref saveErrors, ref saveWarnings);
            Require(saved && saveErrors == 0 && File.Exists(destination), "Saving native part failed: " + saveErrors);
            sw.CloseDoc(imported.GetTitle());
            ownImport = false;
            reopened = sw.OpenDoc6(destination, 1, 3, "", ref reopenErrors, ref reopenWarnings);
            Require(reopened != null, "Reopening transferred part failed: " + reopenErrors);
            ownReopen = !prior.Any(d => object.ReferenceEquals(d, reopened));
            Require(ownReopen && string.Equals(Path.GetFullPath(reopened.GetPathName()), destination,
                    StringComparison.OrdinalIgnoreCase), "Reopened document path mismatch.");
            int[] again = TransferBodyCounts(reopened);
            Require(again.SequenceEqual(counts), "Reopened STEP body inventory differs after native save.");
            Require(inputHash == Hash(input), "Source STEP changed during transfer.");
            var record = new {
                source = input, source_sha256 = inputHash, model = destination, model_sha256 = Hash(destination),
                solid_bodies = counts[0], sheet_bodies = counts[1], wire_bodies = counts[2],
                import_code = readErrors, save_warnings = saveWarnings, reopen_code = reopenErrors,
                reopen_warnings = reopenWarnings, checked_by_reopen = true
            };
            Write(Path.Combine(directory, "import.json"), record);
            Console.WriteLine(Json.Serialize(record));
        } finally {
            if (ownReopen) sw.CloseDoc(reopened.GetTitle());
            if (ownImport) sw.CloseDoc(imported.GetTitle());
            if (previousTitle != null) {
                int activationErrors = 0;
                sw.ActivateDoc3(previousTitle, false, 0, ref activationErrors);
            }
        }
    }
}
