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
        with zipfile.ZipFile(staging / "payload.zip", "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(bundle.rglob("*")):
                if path.is_file():
                    name = path.relative_to(bundle).as_posix()
                    with path.open("rb") as blob:
                        hashes[name] = hashlib.file_digest(blob, "sha256").hexdigest()
                    archive.write(path, name)

        # Fingerprint the contents, not ZIP timestamps. The same manifest is the
        # on-disk completion marker and the inventory used for careful cleanup.
        manifest = {"schema": 1, "version": version, "files": hashes}
        (staging / "ready.json").write_bytes(json.dumps(manifest, sort_keys=True).encode())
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
                "/reference:System.Drawing.dll",
                "/reference:System.Windows.Forms.dll",
                f"/win32icon:{HERE / 'assets' / 'ras_parallel_runner.ico'}",
                "/resource:payload.zip,payload.zip",
                "/resource:ready.json,ready.json",
                f"/out:{EXE}",
                "Version.cs",
                HERE / "Launcher.cs",
            ],
            cwd=staging,
            check=True,
        )
        (staging / EXE).replace(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    build_launcher(args.bundle, args.output, args.version)
