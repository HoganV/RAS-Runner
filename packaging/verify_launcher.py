"""Exercise the downloadable EXE as a standard user, without touching real caches."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path)
    parser.add_argument("report", type=Path)
    parser.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    verify_launcher(args.executable.resolve(), args.report.resolve(), args.timeout)
