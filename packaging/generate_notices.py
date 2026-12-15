"""Generate THIRD_PARTY_NOTICES.txt for bundled runtime dependencies."""

from __future__ import annotations

import argparse
import importlib.metadata as metadata
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_FILE = ROOT / "src" / "ras_parallel_runner" / "__init__.py"

_DEV_ONLY_PACKAGES = {
    "altgraph",
    "colorama",
    "iniconfig",
    "macholib",
    "packaging",
    "pefile",
    "pluggy",
    "pygments",
    "pyinstaller",
    "pyinstaller-hooks-contrib",
    "pytest",
    "pywin32-ctypes",
    "ruff",
    "setuptools",
}

_LICENSE_FILE_PATTERNS = (
    "license",
    "licence",
    "copying",
    "notice",
    "third_party",
    "third-party",
    "authors",
)


def read_app_version() -> str:
    text = INIT_FILE.read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not match:
        raise RuntimeError(f"Could not read __version__ from {INIT_FILE}")
    return match.group(1)


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _extract_license_summary(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    for key in ("License-Expression", "License"):
        value = meta.get(key)
        if value and value.strip() and value.strip().upper() != "UNKNOWN":
            first_line = value.strip().splitlines()[0].strip()
            if len(first_line) <= 120:
                return first_line
            return first_line[:117] + "..."
    classifiers = [
        c.split("::")[-1].strip()
        for c in (meta.get_all("Classifier") or [])
        if c.startswith("License ::")
    ]
    if classifiers:
        return "; ".join(dict.fromkeys(classifiers))
    return "See package license text below"


def _extract_homepage(dist: metadata.Distribution) -> str:
    meta = dist.metadata
    home = meta.get("Home-page")
    if home and home.strip() and home.strip().upper() != "UNKNOWN":
        return home.strip()
    for entry in meta.get_all("Project-URL") or []:
        parts = [p.strip() for p in entry.split(",", 1)]
        if len(parts) == 2 and parts[1].startswith(("http://", "https://")):
            return parts[1]
    return ""


def _collect_license_texts(dist: metadata.Distribution) -> list[tuple[str, str]]:
    seen_paths: set[Path] = set()
    results: list[tuple[str, str]] = []

    for rel in sorted(dist.files or [], key=lambda p: str(p).lower()):
        rel_str = str(rel).replace("\\", "/")
        lower = rel_str.lower()
        name_lower = Path(rel_str).name.lower()
        in_dist_info = ".dist-info/" in lower
        is_license_file = any(pat in name_lower for pat in _LICENSE_FILE_PATTERNS)
        if not is_license_file:
            continue
        if not in_dist_info and not lower.endswith((".txt", ".md", ".rst")):
            continue
        if lower.endswith((".py", ".pyc", ".pyd", ".dll", ".so", ".json")):
            continue
        full_path = Path(dist.locate_file(rel))
        if not full_path.is_file() or full_path in seen_paths:
            continue
        seen_paths.add(full_path)
        try:
            content = full_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if content:
            results.append((rel_str, content))

    return results


def _runtime_distributions() -> list[metadata.Distribution]:
    all_dists: dict[str, metadata.Distribution] = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if not name:
            continue
        all_dists[_normalize_name(name)] = dist

    selected: list[metadata.Distribution] = []
    for norm_name in sorted(all_dists):
        if norm_name == "ras-parallel-runner":
            continue
        if norm_name in _DEV_ONLY_PACKAGES:
            continue
        selected.append(all_dists[norm_name])
    return selected


def generate_notices(output_path: Path) -> Path:
    version = read_app_version()
    dists = _runtime_distributions()

    lines: list[str] = [
        f"RAS Parallel Runner v{version}",
        "Third-Party Open-Source Software Notices and Licenses",
        "=" * 78,
        "",
        "This binary distribution bundles Python and the third-party packages listed",
        "below. Each component remains subject to its respective license.",
        "",
        "Summary of Bundled Runtime Packages",
        "-" * 78,
    ]

    for dist in dists:
        name = dist.metadata["Name"]
        ver = dist.version
        lic = _extract_license_summary(dist)
        home = _extract_homepage(dist)
        entry = f"- {name} {ver} | License: {lic}"
        if home:
            entry += f" | {home}"
        lines.append(entry)

    lines.extend(["", "=" * 78, "Full Package License and Notice Texts", "=" * 78, ""])

    for dist in dists:
        name = dist.metadata["Name"]
        ver = dist.version
        lic = _extract_license_summary(dist)
        lines.extend(
            [
                f"### {name} {ver}",
                f"Declared License: {lic}",
                "-" * 78,
            ]
        )
        license_texts = _collect_license_texts(dist)
        if license_texts:
            for rel_path, content in license_texts:
                lines.extend([f"[{rel_path}]", "", content, ""])
        else:
            meta_license = dist.metadata.get("License")
            if meta_license and meta_license.strip():
                lines.extend([meta_license.strip(), ""])
            else:
                lines.extend(["(No standalone license file present in package metadata.)", ""])
        lines.append("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate THIRD_PARTY_NOTICES.txt")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "build" / "THIRD_PARTY_NOTICES.txt",
        help="Destination path for THIRD_PARTY_NOTICES.txt",
    )
    args = parser.parse_args()
    out = generate_notices(args.output)
    print(f"Generated notices: {out} ({out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
