"""Exercise the downloadable EXE as a standard user, without touching real caches."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from packaging.version import Version

from ras_parallel_runner import runtime_cache, updates

# These are the first updater's public identifiers, not the current build's
# settings. See docs/launcher-compatibility.md before changing this check.
_BASELINE = "0.1.5"
_V1_PACKAGE = "RasParallelRunner-update-win-x64.zip"


def _release(archive: Path, version: str) -> updates.Release:
    with archive.open("rb") as data:
        digest = hashlib.file_digest(data, "sha256").hexdigest()
    return updates.Release(version, archive.stat().st_size, digest)


def _verify_old_launcher(
    work: Path, app_version: str, package: Path, release: updates.Release, timeout: int
) -> None:
    """Can the first launcher still use the ZIP and receipt produced today?"""
    work.mkdir()
    repo = Path(__file__).resolve().parents[1]
    source = "packaging/Launcher.cs"
    if Version(app_version) > Version(_BASELINE):
        # A simultaneous change to both sides must not silently raise the minimum
        # launcher version. Use the release tag, never HEAD, after the first release.
        try:
            code = subprocess.check_output(
                ["git", "show", f"refs/tags/v{_BASELINE}:{source}"], cwd=repo
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"Missing local v{_BASELINE} launcher tag") from exc
    else:
        # The baseline itself must be buildable before its tag exists.
        code = (repo / source).read_bytes()
    (work / "Launcher.cs").write_bytes(code)
    (work / "Version.cs").write_text(
        f'[assembly: System.Reflection.AssemblyInformationalVersion("{_BASELINE}")]',
        encoding="utf-8",
    )
    # Compile only the original reader. Deliberately omit the embedded fallback:
    # success must come from the update, even if its binaries match this build.
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    exe = work / "Original launcher.exe"
    subprocess.run(
        [
            compiler, "/nologo", "/target:winexe", "/platform:x64", f"/out:{exe}",
            "/reference:System.IO.Compression.dll,System.IO.Compression.FileSystem.dll",
            "/reference:System.Runtime.Serialization.dll,System.Security.dll",
            "/reference:System.Drawing.dll,System.Windows.Forms.dll", "Version.cs", "Launcher.cs",
        ],
        cwd=work, check=True,
    )
    local = work / "Local Data"
    root = local / "RasParallelRunner" / "runtime"
    root.mkdir(parents=True)
    (root / ".prepare.lock").touch()
    staged = work / _V1_PACKAGE
    shutil.copyfile(package, staged)
    updates._publish(root, staged, release)
    report = work / "old-launcher.json"
    subprocess.run(
        [exe, "--self-test", report], cwd=work, check=True, timeout=timeout,
        env={**os.environ, "LOCALAPPDATA": str(local), "QT_QPA_PLATFORM": "offscreen"},
    )
    result = json.loads(report.read_bytes())
    assert result["status"] == "passed" and result["version"] == app_version
    with zipfile.ZipFile(package) as archive:
        fingerprint = hashlib.sha256(archive.read("ready.json")).hexdigest()[:16]
    expected = root / f"{release.version}-{fingerprint}"
    assert Path(result["environment"]["runtime"]).samefile(expected)
    assert Path(result["environment"]["executable"]).samefile(expected / "RasParallelRunner.exe")
    # The updated app must leave a working cleanup script even under the original
    # launcher. Exercise Windows PowerShell against only this disposable profile.
    script = root.parent / runtime_cache.CLEANUP_SCRIPT
    assert script.read_bytes() == Path(runtime_cache.__file__).with_name(script.name).read_bytes()
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", script, "-Apply"],
        cwd=work, check=True, timeout=timeout, env={**os.environ, "LOCALAPPDATA": str(local)},
    )
    assert not root.exists(), "Standalone cleanup left a runtime or installed update"
    assert script.is_file() and exe.is_file()
    print(f"Verified v{_BASELINE} launcher -> v{release.version} update (app v{app_version}).")


def verify_launcher(executable: Path, report: Path, timeout: int) -> None:
    with tempfile.TemporaryDirectory(prefix="rpr-") as tmp:
        base = Path(tmp)
        download = base / "Downloads"
        download.mkdir()
        exe = Path(shutil.copyfile(executable, download / executable.name))
        local = base / "Local Data"
        root = local / "RasParallelRunner" / "runtime"
        env = {**os.environ, "LOCALAPPDATA": str(local), "QT_QPA_PLATFORM": "offscreen"}

        def launch(*args: str) -> None:
            subprocess.run([exe, *args], env=env, cwd=base, timeout=timeout, check=True)

        # Both launchers need the same fresh cache. Only one may extract it.
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(launch, "--version")
            second = pool.submit(launch, "--version")
            first.result()
            second.result()
        (runtime,) = [p for p in root.iterdir() if p.is_dir()]
        marker = runtime / "ready.json"
        fingerprint = hashlib.sha256(marker.read_bytes()).hexdigest()[:16]
        assert runtime.name.endswith("-" + fingerprint)
        assert list(download.iterdir()) == [exe], "Launcher created companion files"
        assert (root.parent / runtime_cache.CLEANUP_SCRIPT).is_file()

        # A different filename, parent, and working directory must reuse the
        # runtime. Set a distinctive timestamp to catch even identical re-extraction.
        guide = runtime / "docs" / "user-guide.md"
        original = guide.read_bytes()
        os.utime(guide, (1_600_000_000, 1_600_000_000))
        relocated = base / "Moved copy"
        relocated.mkdir()
        exe = exe.rename(relocated / "Runner ①.exe")
        launch("--self-test", str(report), "--log-file", "relative log ①.txt")
        data = json.loads(report.read_bytes())
        tls = data["checks"]["core_dependencies"]["details"]["openssl"]
        assert tls == ssl.OPENSSL_VERSION, f"Bundled {tls}, expected {ssl.OPENSSL_VERSION}"
        # Windows may expand %TEMP%'s short username in the child process.
        actual = Path(data["environment"]["executable"])
        expected = runtime / executable.name
        assert actual.samefile(expected), f"Ran {actual}, expected {expected}"
        detected = data["environment"]["runtime"]
        assert detected and Path(detected).samefile(runtime), f"Unrecognized runtime: {detected}"
        assert (base / "relative log ①.txt").is_file(), "Lost arguments or working directory"
        assert guide.stat().st_mtime == 1_600_000_000, "Warm launch replaced runtime"
        assert list(relocated.iterdir()) == [exe]
        assert (runtime / "LICENSE").is_file()
        assert (runtime / "docs" / "remote.md").is_file()
        assert (runtime / "docs" / "experiments.md").is_file()

        # Same-size corruption and interrupted publication must both self-heal.
        guide.write_bytes(b"!" * len(original))
        launch("--version")
        assert guide.read_bytes() == original, "Cached file corruption was missed"
        guide.unlink()
        marker.unlink()
        runtime.rename(root / (runtime.name + ".preparing"))
        launch("--version")
        assert guide.read_bytes() == original and marker.is_file()
        assert [p for p in root.iterdir() if p.is_dir()] == [runtime]
        print("Verified concurrent extraction, relocation, warm reuse, repair and recovery.")

        # The public updater ZIP must match the inventory the EXE actually ran.
        package = executable.with_name(_V1_PACKAGE)
        candidate = _release(package, data["version"])
        updates._verify(package, candidate, Event())
        with zipfile.ZipFile(package) as archive:
            assert archive.read("ready.json") == marker.read_bytes()

        # Simulate the next release offline with the same known-good binaries.
        # Exercise the actual Python -> DPAPI -> .NET handoff through this EXE.
        future = "65535.0.0"
        manifest = json.loads(marker.read_bytes())
        manifest["version"] = future
        inventory = json.dumps(manifest, sort_keys=True).encode()
        selected = root / f"{future}-{hashlib.sha256(inventory).hexdigest()[:16]}"
        fixture = base / "new release.zip"
        with zipfile.ZipFile(fixture, "w") as archive:
            for name in manifest["files"]:
                archive.write(runtime / name, name)
            archive.writestr("ready.json", inventory)
        release = _release(fixture, future)
        # Later stables must work byte-for-byte. The first build cannot update
        # to itself, and the stable channel never accepts prerelease versions.
        version = Version(candidate.version)
        if version > Version(_BASELINE) and not version.is_prerelease:
            _verify_old_launcher(base / "v1", candidate.version, package, candidate, timeout)
        else:
            _verify_old_launcher(base / "v1", candidate.version, fixture, release, timeout)
        updates._publish(root, fixture, release)
        launch("--bundled", "--version")
        assert not selected.exists(), "Explicit rollback selected the update"
        launch("--version")
        assert (selected / "ready.json").read_bytes() == inventory
        (selected / "docs" / "user-guide.md").unlink()
        launch("--version")
        assert (selected / "docs" / "user-guide.md").read_bytes() == original
        # A damaged package must never be trusted, even with a warm runtime.
        (root / f"update-{release.sha256}.zip").write_bytes(b"damaged")
        os.utime(marker, (1_600_000_000, 1_600_000_000))
        launch("--version")
        assert marker.stat().st_mtime > 1_600_000_000, "Did not fall back to the bundled build"
        print("Verified update package, activation, repair, rollback and damaged-package fallback.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    verify_launcher(args.executable.resolve(), args.report.resolve(), args.timeout)
