"""Wrap the tested PyInstaller layout in a self-contained Windows launcher."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXE = "RasParallelRunner.exe"
# Existing launchers depend on the asset name and manifest; see docs/launcher-compatibility.md.
UPDATE = "RasParallelRunner-update-win-x64.zip"


def build_launcher(bundle: Path, output: Path, version: str) -> None:
    match = re.fullmatch(r"(\d+\.\d+\.\d+)(?:(?:a|b|rc)(\d+))?", version)
    if not match or not (bundle / EXE).is_file():
        raise ValueError(f"Invalid version or missing application in {bundle}: {version}")
    file_version = f"{match[1]}.{match[2] or '0'}"
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as work:
        staging = Path(work)
        hashes = {}
        # Publish exactly the archive embedded in the launcher. Both launch paths
        # use the same manifest, cache identity, extraction and repair code.
        with zipfile.ZipFile(staging / UPDATE, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(bundle.rglob("*")):
                if path.is_file():
                    name = path.relative_to(bundle).as_posix()
                    with path.open("rb") as blob:
                        hashes[name] = hashlib.file_digest(blob, "sha256").hexdigest()
                    archive.write(path, name)

            manifest = {"schema": 1, "version": version, "files": hashes}
            archive.writestr("ready.json", json.dumps(manifest, sort_keys=True).encode())
        (staging / "Version.cs").write_text(
            f"""using System.Reflection;
[assembly: AssemblyTitle("RAS Parallel Runner")]
[assembly: AssemblyProduct("RAS Parallel Runner")]
[assembly: AssemblyCompany("RAS Parallel Runner")]
[assembly: AssemblyVersion("{file_version}")]
[assembly: AssemblyFileVersion("{file_version}")]
[assembly: AssemblyInformationalVersion("{version}")]
""",
            encoding="utf-8",
        )
        subprocess.run(
            [
                compiler,
                "/nologo",
                "/target:winexe",
                "/platform:x64",
                "/optimize+",
                "/reference:System.IO.Compression.dll",
                "/reference:System.IO.Compression.FileSystem.dll",
                "/reference:System.Runtime.Serialization.dll",
                "/reference:System.Security.dll",
                "/reference:System.Drawing.dll",
                "/reference:System.Windows.Forms.dll",
                f"/win32icon:{HERE / 'assets' / 'ras_parallel_runner.ico'}",
                f"/resource:{UPDATE},payload.zip",
                f"/out:{EXE}",
                "Version.cs",
                HERE / "Launcher.cs",
            ],
            cwd=staging,
            check=True,
        )
        (staging / EXE).replace(output)
        (staging / UPDATE).replace(output.parent / UPDATE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    build_launcher(args.bundle, args.output, args.version)
