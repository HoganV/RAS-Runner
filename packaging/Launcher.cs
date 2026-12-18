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
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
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
    const int Restart = 75; // ui/updates.py; only the interactive child can request a restart.

    // Start painting before accessing AppData or opening the large payload. The UI
    // thread keeps pumping messages even during a slow disk read or a cache lock.
    sealed class Splash : Form
    {
        public volatile bool Ready;
        public volatile string Status = "Starting up\u2026";
        public volatile int Percent = -1;
        readonly Label status, percent;
        readonly Panel track, bar;
        int frame;

        public Splash()
        {
            Text = App;
            Font = new Font("Segoe UI", 10);
            AutoScaleMode = AutoScaleMode.Dpi;
            StartPosition = FormStartPosition.CenterScreen;
            FormBorderStyle = FormBorderStyle.None;
            ControlBox = false;
            ClientSize = new Size(414, 146);
            BackColor = Color.FromArgb(25, 37, 48);
            ForeColor = Color.FromArgb(240, 246, 250);
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            Controls.Add(new PictureBox {
                Image = Icon.ToBitmap(), SizeMode = PictureBoxSizeMode.Zoom,
                Bounds = new Rectangle(25, 25, 36, 36)
            });
            Controls.Add(new Label {
                Text = App, Font = new Font("Segoe UI", 14, FontStyle.Bold),
                Bounds = new Rectangle(70, 26, 325, 34), TextAlign = ContentAlignment.MiddleLeft
            });
            status = new Label { Bounds = new Rectangle(24, 78, 302, 25), Text = Status };
            percent = new Label { Bounds = new Rectangle(326, 78, 64, 25), TextAlign = ContentAlignment.TopRight };
            track = new Panel { Bounds = new Rectangle(26, 111, 362, 5), BackColor = Color.FromArgb(53, 76, 91) };
            bar = new Panel { Height = 5, Width = 90, BackColor = Color.FromArgb(93, 225, 206) };
            track.Controls.Add(bar);
            Controls.AddRange(new Control[] { status, percent, track });
        }

        public void Tick()
        {
            int value = Percent;
            status.Text = Status;
            percent.Text = value < 0 ? "" : value + "%";
            int width = track.Width;
            int left = (frame++ * 6) % (width + width / 4) - width / 4;
            bar.SetBounds(value < 0 ? left : 0, 0, value < 0 ? width / 4 : width * value / 100, track.Height);
        }
    }

    static void Report(Splash splash, string status, int percent = -1)
    {
        if (splash == null) return;
        splash.Status = status;
        splash.Percent = percent;
    }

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

    static bool Verified(string directory, Manifest manifest, string markerHash, Splash splash)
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
                Report(splash, "Verifying v" + manifest.Version + "\u2026", 100 * count / (manifest.Files.Count + 1));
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

    static void Extract(string target, ZipArchive zip, Manifest manifest, string markerHash, Splash splash)
    {
        string staging = target + ".preparing";
        DiscardIncomplete(staging, manifest);
        Directory.CreateDirectory(staging);
        int count = 0;
        foreach (var entry in zip.Entries)
        {
            string name = entry.FullName;
            string path = Path.GetFullPath(Path.Combine(staging, name));
            if (!path.StartsWith(staging + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase)
                || name != Relative(staging, path) || name.Contains(":")
                || (name != Marker && !manifest.Files.ContainsKey(name)))
                throw new InvalidDataException("Invalid bundled file: " + name);
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            entry.ExtractToFile(path);
            Report(splash, "Unpacking v" + manifest.Version + "\u2026", 100 * ++count / zip.Entries.Count);
        }
        if (!Verified(staging, manifest, markerHash, splash))
            throw new InvalidDataException("The application bundle failed verification. Download a fresh copy.");
        DiscardIncomplete(target, manifest);
        Directory.Move(staging, target);
    }

    static string Prepare(string root, Stream payload, string version, Splash splash)
    {
        Report(splash, "Preparing v" + version + "\u2026");
        using (var zip = new ZipArchive(payload, ZipArchiveMode.Read))
        {
            var entry = zip.GetEntry(Marker);
            if (entry == null || entry.Length > 4 * 1024 * 1024 || zip.Entries.Count > 20000
                || zip.Entries.Sum(e => e.Length) > 1024L * 1024 * 1024)
                throw new InvalidDataException("Invalid runtime archive.");
            Manifest manifest;
            string markerHash;
            using (var hash = new SHA256CryptoServiceProvider())
            using (var source = entry.Open())
                markerHash = Digest(hash, source);
            using (var source = entry.Open())
            {
                var settings = new DataContractJsonSerializerSettings { UseSimpleDictionaryFormat = true };
                manifest = (Manifest)new DataContractJsonSerializer(typeof(Manifest), settings).ReadObject(source);
            }
            if (manifest.Schema != 1 || manifest.Version != version || !manifest.Files.ContainsKey(Exe)
                || manifest.Files.Count + 1 != zip.Entries.Count)
                throw new InvalidDataException("Unsupported runtime manifest.");
            string target = Path.Combine(root, version + "-" + markerHash.Substring(0, 16));
            if (!Verified(target, manifest, markerHash, splash))
                Extract(target, zip, manifest, markerHash, splash);
            return target;
        }
    }

    // Never select an executable by scanning writable cache directories. Only
    // accept a stable, newer package pinned by the per-user update receipt.
    static string PrepareUpdate(string root, string bundled, Splash splash)
    {
        string receipt = Path.Combine(root, ".update");
        if (!File.Exists(receipt)) return null;
        RejectLink(receipt);
        if (new FileInfo(receipt).Length > 16384)
            throw new InvalidDataException("Invalid update receipt.");
        var data = ProtectedData.Unprotect(File.ReadAllBytes(receipt), null, DataProtectionScope.CurrentUser);
        var match = Regex.Match(Encoding.ASCII.GetString(data), @"\ARPR1 ([0-9]+\.[0-9]+\.[0-9]+) ([0-9a-f]{64})\z");
        if (!match.Success) throw new InvalidDataException("Invalid update receipt.");
        string version = match.Groups[1].Value;
        string digest = match.Groups[2].Value;
        string baseVersion = Regex.Replace(bundled, @"(a|b|rc)\d+$", "");
        int comparison = new Version(version).CompareTo(new Version(baseVersion));
        if (comparison < 0 || (comparison == 0 && bundled == baseVersion)) return null;

        Report(splash, "Checking update v" + version + "\u2026");
        string path = Path.Combine(root, "update-" + digest + ".zip");
        RejectLink(path);
        using (var payload = File.OpenRead(path))
        using (var hash = new SHA256CryptoServiceProvider())
        {
            if (payload.Length > 512L * 1024 * 1024 || Digest(hash, payload) != digest)
                throw new InvalidDataException("The update package failed verification.");
            payload.Position = 0;
            return Prepare(root, payload, version, splash);
        }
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

    static int Run(string[] args, bool bundledOnly, Splash splash)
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

        var assembly = Assembly.GetExecutingAssembly();
        string bundled = assembly.GetCustomAttribute<AssemblyInformationalVersionAttribute>().InformationalVersion;
        bool failed = false;
        while (true)
        {
            bool updated = false;
            FileStream lease;
            string target = null;
            Report(splash, "Checking installed versions\u2026");
            using (AcquireLock(root))
            {
                if (!bundledOnly && !failed)
                {
                    try { target = PrepareUpdate(root, bundled, splash); }
                    catch (Exception) { failed = true; }
                }
                updated = target != null;
                if (!updated)
                    using (var payload = assembly.GetManifestResourceStream("payload.zip"))
                        target = Prepare(root, payload, bundled, splash);
                string marker = Path.Combine(target, Marker);
                try { File.SetLastWriteTimeUtc(marker, DateTime.UtcNow); }
                catch (IOException) { /* Another copy is already using this build. */ }
                lease = File.OpenRead(marker);
            }
            Report(splash, "Opening " + App + "\u2026");
            var start = new ProcessStartInfo {
                FileName = Path.Combine(target, Exe),
                Arguments = String.Join(" ", args.Select(Quote)),
                WorkingDirectory = Environment.CurrentDirectory,
                UseShellExecute = false
            };
            start.EnvironmentVariables["RPR_LAUNCHER_VERSION"] = splash == null ? "" : bundled;
            start.EnvironmentVariables["RPR_UPDATE_FAILED"] = failed ? "1" : "0";
            using (lease)
            {
                Process child;
                try { child = Process.Start(start); }
                catch (System.ComponentModel.Win32Exception)
                {
                    if (!updated) throw;
                    failed = true;
                    continue;
                }
                using (child)
                {
                    // Qt loads after the Python bootloader. Wait for a visible,
                    // unowned window, not just process creation or input-idle.
                    if (splash != null)
                    {
                        while (!child.WaitForExit(60))
                        {
                            child.Refresh();
                            if (child.MainWindowHandle == IntPtr.Zero) continue;
                            splash.Ready = true;
                            break;
                        }
                    }
                    child.WaitForExit();
                    if (updated && splash != null && !splash.Ready && child.ExitCode != 0)
                    {
                        failed = true;
                        continue;
                    }
                    return child.ExitCode;
                }
            }
        }
    }

    static int Interactive(string[] args, bool bundledOnly)
    {
        using (var splash = new Splash())
        using (var timer = new System.Windows.Forms.Timer { Interval = 40 })
        {
            splash.Show();
            splash.Refresh();
            var task = Task.Run(() => Run(args, bundledOnly, splash));
            timer.Tick += delegate {
                if (splash.Ready || task.IsCompleted) splash.Close();
                else splash.Tick();
            };
            timer.Start();
            Application.Run(splash);
            timer.Stop();
            return task.GetAwaiter().GetResult();
        }
    }

    [STAThread]
    public static int Main(string[] args)
    {
        bool unattended = args.Any(a => a == "--version" || a == "--self-test" || a.StartsWith("--self-test="));
        try
        {
            bool bundledOnly = args.Contains("--bundled");
            args = args.Where(a => a != "--bundled").ToArray();
            if (unattended) return Run(args, bundledOnly, null);
            Application.EnableVisualStyles();
            int result = Interactive(args, bundledOnly);
            while (result == Restart)
                result = Interactive(new string[0], false);
            return result;
        }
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
