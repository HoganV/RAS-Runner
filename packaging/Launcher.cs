// Bootstrap the embedded bundle before Python or Qt is available.
// Keep compatible with the .NET Framework C# 5 compiler shipped with Windows.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Reflection;
using System.Runtime.Serialization;
using System.Runtime.Serialization.Json;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;

[DataContract]
internal sealed class Manifest
{
    [DataMember(Name = "schema")] public int Schema { get; set; }
    [DataMember(Name = "version")] public string Version { get; set; }
    [DataMember(Name = "files")] public Dictionary<string, string> Files { get; set; }
}

internal static class Launcher
{
    const string App = "RAS Parallel Runner";
    const string Exe = "RasParallelRunner.exe";
    const string Marker = "ready.json";

    static string Digest(SHA256 hash, Stream stream)
    {
        return BitConverter.ToString(hash.ComputeHash(stream)).Replace("-", "").ToLowerInvariant();
    }

    static FileStream AcquireLock(string root)
    {
        var timer = Stopwatch.StartNew();
        while (true)
        {
            try
            {
                return File.Open(Path.Combine(root, ".prepare.lock"), FileMode.OpenOrCreate,
                                 FileAccess.ReadWrite, FileShare.None);
            }
            catch (IOException error)
            {
                if ((error.HResult & 0xffff) != 32 || timer.Elapsed.TotalSeconds >= 120)
                    throw;
                Thread.Sleep(100);
            }
        }
    }

    static void RejectLink(string path)
    {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("Unexpected link in the runtime cache: " + path);
    }

    // Never follow a junction, including during recovery of an interrupted extraction.
    static IEnumerable<string> Walk(string path)
    {
        RejectLink(path);
        foreach (string file in Directory.EnumerateFiles(path))
        {
            RejectLink(file);
            yield return file;
        }
        foreach (string subdir in Directory.EnumerateDirectories(path))
            foreach (string file in Walk(subdir))
                yield return file;
    }

    static string Relative(string directory, string path)
    {
        return path.Substring(directory.Length + 1).Replace('\\', '/');
    }

    static bool Verified(string directory, Manifest manifest, string markerHash)
    {
        if (!Directory.Exists(directory))
            return false;
        int count = 0;
        using (var hash = new SHA256CryptoServiceProvider())
        {
            foreach (string path in Walk(directory))
            {
                string expected;
                string name = Relative(directory, path);
                if (name == Marker)
                    expected = markerHash;
                else if (!manifest.Files.TryGetValue(name, out expected))
                    return false;
                using (var input = File.OpenRead(path))
                    if (Digest(hash, input) != expected)
                        return false;
                count++;
            }
        }
        return count == manifest.Files.Count + 1;
    }

    static void DiscardIncomplete(string directory, Manifest manifest)
    {
        if (!Directory.Exists(directory))
            return;
        RejectLink(directory);
        string marker = Path.Combine(directory, Marker);
        if (File.Exists(marker))
        {
            // A live launcher holds this marker open until its child exits.
            using (File.Open(marker, FileMode.Open, FileAccess.Read, FileShare.None)) { }
        }
        foreach (string path in Walk(directory))
        {
            string name = Relative(directory, path);
            if (name != Marker && !manifest.Files.ContainsKey(name))
            {
                // Preserve unexpected user files instead of deleting them during repair.
                Directory.Move(directory, directory + ".saved-" + Guid.NewGuid().ToString("N"));
                return;
            }
        }
        Directory.Delete(directory, true);
    }

    static void Extract(string target, Manifest manifest, string markerHash, bool unattended)
    {
        string staging = target + ".preparing";
        DiscardIncomplete(staging, manifest);
        Directory.CreateDirectory(staging);
        using (var splash = unattended ? null : ShowProgress())
        using (var payload = Assembly.GetExecutingAssembly().GetManifestResourceStream("payload.zip"))
        using (var zip = new ZipArchive(payload, ZipArchiveMode.Read))
        {
            foreach (var entry in zip.Entries)
            {
                string path = Path.GetFullPath(Path.Combine(staging, entry.FullName));
                if (!path.StartsWith(staging + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)
                    || !manifest.Files.ContainsKey(entry.FullName))
                    throw new InvalidDataException("Invalid bundled file: " + entry.FullName);
                Directory.CreateDirectory(Path.GetDirectoryName(path));
                entry.ExtractToFile(path);
                if (splash != null)
                    Application.DoEvents();
            }
            using (var source = Assembly.GetExecutingAssembly().GetManifestResourceStream(Marker))
            using (var ready = File.Create(Path.Combine(staging, Marker)))
                source.CopyTo(ready);
            if (!Verified(staging, manifest, markerHash))
                throw new InvalidDataException("The application bundle failed verification. Download a fresh EXE.");
            DiscardIncomplete(target, manifest);
            Directory.Move(staging, target);
        }
    }

    static Form ShowProgress()
    {
        Application.EnableVisualStyles();
        var form = new Form {
            Text = App, StartPosition = FormStartPosition.CenterScreen,
            FormBorderStyle = FormBorderStyle.FixedDialog, ControlBox = false,
            ClientSize = new Size(350, 84), Padding = new Padding(16)
        };
        form.Controls.Add(new Label { Text = "Preparing " + App + "\u2026", Dock = DockStyle.Top });
        form.Controls.Add(new ProgressBar { Style = ProgressBarStyle.Marquee, Dock = DockStyle.Bottom });
        form.Show();
        form.Refresh();
        return form;
    }

    // ProcessStartInfo.ArgumentList isn't available on .NET Framework. Quote
    // according to the Windows CRT, including quotes and trailing backslashes.
    static string Quote(string arg)
    {
        var text = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\') { slashes++; continue; }
            text.Append('\\', c == '"' ? 2 * slashes + 1 : slashes).Append(c);
            slashes = 0;
        }
        return text.Append('\\', 2 * slashes).Append('"').ToString();
    }

    static int Run(string[] args, bool unattended)
    {
        string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        if (String.IsNullOrEmpty(local))
            local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local))
            throw new IOException("Windows Local AppData is unavailable.");
        Environment.SetEnvironmentVariable("LOCALAPPDATA", local);
        string appData = Path.GetFullPath(Path.Combine(local, "RasParallelRunner"));
        string root = Path.Combine(appData, "runtime");
        Directory.CreateDirectory(appData);
        RejectLink(appData);
        Directory.CreateDirectory(root);
        RejectLink(root);

        Manifest manifest;
        string markerHash;
        using (var source = Assembly.GetExecutingAssembly().GetManifestResourceStream(Marker))
        using (var hash = new SHA256CryptoServiceProvider())
        {
            markerHash = Digest(hash, source);
            source.Position = 0;
            var settings = new DataContractJsonSerializerSettings { UseSimpleDictionaryFormat = true };
            manifest = (Manifest)new DataContractJsonSerializer(typeof(Manifest), settings).ReadObject(source);
        }
        if (manifest.Schema != 1 || !manifest.Files.ContainsKey(Exe))
            throw new InvalidDataException("Unsupported runtime manifest.");
        string target = Path.Combine(root, manifest.Version + "-" + markerHash.Substring(0, 16));
        FileStream lease;
        using (AcquireLock(root))
        {
            if (!Verified(target, manifest, markerHash))
                Extract(target, manifest, markerHash, unattended);
            string marker = Path.Combine(target, Marker);
            try { File.SetLastWriteTimeUtc(marker, DateTime.UtcNow); }
            catch (IOException) { /* Another copy is already using this build. */ }
            lease = File.OpenRead(marker);
        }
        using (lease)
        using (var child = Process.Start(new ProcessStartInfo {
            FileName = Path.Combine(target, Exe),
            Arguments = String.Join(" ", args.Select(Quote)),
            WorkingDirectory = Environment.CurrentDirectory,
            UseShellExecute = false
        }))
        {
            child.WaitForExit();
            return child.ExitCode;
        }
    }

    [STAThread]
    public static int Main(string[] args)
    {
        bool unattended = args.Any(a => a == "--version" || a == "--self-test" || a.StartsWith("--self-test="));
        try { return Run(args, unattended); }
        catch (Exception error)
        {
            if (unattended)
                Console.Error.WriteLine(error);
            else
                MessageBox.Show("Could not prepare " + App + ".\n\n" + error.Message
                    + "\n\nClose other copies, check available space in Local AppData and try again.",
                    App, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
