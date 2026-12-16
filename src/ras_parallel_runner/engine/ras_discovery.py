"""HEC-RAS Windows installation discovery, PE version identification, and TCU preflight."""

from __future__ import annotations

import ctypes
import logging
import os
import re
import struct
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, Protocol, TypeVar

from ras_commander.ExecutionArtifacts import normalize_program_version
from ras_commander.RasPlan import RasPlan, _iter_plan_key_lines, _split_ras_records
from ras_commander.RasTcu import RasTcu
from ras_commander.RasUtils import RasUtils

logger = logging.getLogger(__name__)

_PRERELEASE_RE = re.compile(
    r"\b(alpha|beta|rc|preview|pre|dev)(?:[\s._-]*(\d+))?\b",
    re.IGNORECASE,
)
_NUMERIC_VERSION_RE = re.compile(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_LOCAL_PLAN_SUFFIX_RE = re.compile(r"^p\d{2,3}$", re.IGNORECASE | re.ASCII)
_PRERELEASE_RANK = {
    "dev": 1,
    "pre": 2,
    "alpha": 3,
    "preview": 4,
    "beta": 5,
    "rc": 6,
}

_DEFAULT_WINDOWS_SEARCH_ROOTS: tuple[Path, ...] = (
    Path(r"C:\Program Files (x86)\HEC\HEC-RAS"),
    Path(r"C:\Program Files\HEC\HEC-RAS"),
    Path(r"D:\Program Files (x86)\HEC\HEC-RAS"),
    Path(r"D:\Program Files\HEC\HEC-RAS"),
    Path(r"D:\HEC\HEC-RAS"),
)


@dataclass(frozen=True)
class RasInstallation:
    """Metadata describing a discovered local HEC-RAS installation."""

    exe: Path
    version: str
    is_prerelease: bool = False
    source: str = ""

    @property
    def display_name(self) -> str:
        return f"HEC-RAS {self.version}" if self.version else f"HEC-RAS ({self.exe.parent.name})"


def _is_prerelease_label(label: str) -> bool:
    return _PRERELEASE_RE.search(label) is not None


def _normalize_numeric_version(raw: str) -> str | None:
    """Normalize numeric version strings (e.g. ``6.6.0.0`` -> ``6.6``, ``7.0.1.0`` -> ``7.0.1``)."""
    match = _NUMERIC_VERSION_RE.search(raw.strip())
    if match is None:
        return None
    major_s, minor_s, patch_s, _rev_s = match.groups()
    major = int(major_s)
    minor = int(minor_s)
    patch = int(patch_s) if patch_s is not None else 0

    # HEC-RAS sometimes stores 6.70 or 6.60 in PE metadata for 6.7 / 6.6.
    if minor >= 10 and minor % 10 == 0 and major in (4, 5, 6, 7) and patch == 0:
        minor //= 10

    if patch > 0:
        return f"{major}.{minor}.{patch}"
    return f"{major}.{minor}"


def _version_sort_key(inst: RasInstallation) -> tuple[int, int, int, int, int, int, str]:
    """Sort key ordering newest stable releases first, then newest prereleases."""
    ver = inst.version or ""
    match = _NUMERIC_VERSION_RE.search(ver)
    if match:
        major = int(match.group(1))
        minor = int(match.group(2))
        patch = int(match.group(3) or 0)
    else:
        major = minor = patch = -1

    pre_match = _PRERELEASE_RE.search(ver)
    is_pre = inst.is_prerelease or pre_match is not None
    if pre_match:
        pre_rank = _PRERELEASE_RANK.get(pre_match.group(1).lower(), 0)
        pre_num = int(pre_match.group(2) or 0)
    else:
        pre_rank = 0
        pre_num = 0

    # 0 = stable before 1 = prerelease; negative numbers for descending order.
    return (
        1 if is_pre else 0,
        -major,
        -minor,
        -patch,
        -pre_rank,
        -pre_num,
        os.path.normcase(str(inst.exe)),
    )


def _read_pe_version_windows(exe: Path) -> str | None:
    """Read Windows PE file version metadata via ``version.dll`` (read-only)."""
    if sys.platform != "win32":
        return None

    try:
        from ctypes import wintypes

        version_dll = ctypes.WinDLL("version", use_last_error=True)

        get_size = version_dll.GetFileVersionInfoSizeW
        get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        get_size.restype = wintypes.DWORD

        get_info = version_dll.GetFileVersionInfoW
        get_info.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        get_info.restype = wintypes.BOOL

        query_value = version_dll.VerQueryValueW
        query_value.argtypes = [
            ctypes.c_void_p,
            wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.UINT),
        ]
        query_value.restype = wintypes.BOOL

        exe_str = str(exe)
        dummy = wintypes.DWORD(0)
        info_size = get_size(exe_str, ctypes.byref(dummy))
        if info_size == 0:
            return None

        buffer = ctypes.create_string_buffer(info_size)
        if not get_info(exe_str, 0, info_size, buffer):
            return None

        # Try StringFileInfo ProductVersion / FileVersion first for human labels.
        trans_ptr = ctypes.c_void_p()
        trans_len = wintypes.UINT(0)
        if query_value(
            buffer,
            r"\VarFileInfo\Translation",
            ctypes.byref(trans_ptr),
            ctypes.byref(trans_len),
        ) and trans_len.value >= 4:
            lang_cp = ctypes.cast(trans_ptr, ctypes.POINTER(wintypes.WORD))
            lang = lang_cp[0]
            codepage = lang_cp[1]
            for field_name in ("ProductVersion", "FileVersion"):
                subblock = f"\\StringFileInfo\\{lang:04x}{codepage:04x}\\{field_name}"
                val_ptr = ctypes.c_void_p()
                val_len = wintypes.UINT(0)
                if query_value(buffer, subblock, ctypes.byref(val_ptr), ctypes.byref(val_len)):
                    if val_ptr.value and val_len.value > 0:
                        text = ctypes.wstring_at(val_ptr.value).strip()
                        if text and _NUMERIC_VERSION_RE.search(text):
                            return text

        # Fallback to fixed VS_FIXEDFILEINFO header.
        fixed_ptr = ctypes.c_void_p()
        fixed_len = wintypes.UINT(0)
        if query_value(buffer, "\\", ctypes.byref(fixed_ptr), ctypes.byref(fixed_len)):
            if fixed_ptr.value and fixed_len.value >= 16:
                raw_fixed = ctypes.string_at(fixed_ptr.value, 16)
                sig_val, _sv, ver_ms, ver_ls = struct.unpack("<IIII", raw_fixed)
                if sig_val == 0xFEEF04BD:
                    major = (ver_ms >> 16) & 0xFFFF
                    minor = ver_ms & 0xFFFF
                    build = (ver_ls >> 16) & 0xFFFF
                    rev = ver_ls & 0xFFFF
                    if major > 0:
                        return f"{major}.{minor}.{build}.{rev}"
    except Exception as exc:
        logger.debug("Could not read PE version from %s: %s", exe, exc)
    return None


def _derive_version_from_folder(folder_name: str) -> str | None:
    """Extract a clean version string from an install folder name."""
    cleaned = folder_name.strip()
    if not cleaned:
        return None
    # Preserve explicit prerelease labels like "6.7 Beta 5" or "7.0.1 RC 1".
    if _NUMERIC_VERSION_RE.search(cleaned) and _is_prerelease_label(cleaned):
        # Strip leading "HEC-RAS " prefix if present.
        return re.sub(r"^hec[-_\s]*ras[\s_-]*", "", cleaned, flags=re.IGNORECASE).strip()
    return _normalize_numeric_version(cleaned)


def identify_installation(exe: Path, *, source: str = "custom") -> RasInstallation:
    """Identify the HEC-RAS version for a specific ``Ras.exe`` executable path.

    Reads Windows PE version metadata when available, preserving prerelease
    qualifiers (e.g., ``Beta``) from either PE metadata or the installation
    directory name, and falling back to folder-name parsing when PE resources
    are unavailable.
    """
    exe_path = Path(exe)
    if not exe_path.exists():
        raise FileNotFoundError(f"HEC-RAS executable not found: {exe_path}")
    if not exe_path.is_file():
        raise ValueError(f"HEC-RAS executable path is not a file: {exe_path}")
    if exe_path.name.casefold() != "ras.exe":
        raise ValueError(
            f"HEC-RAS executable must be named 'Ras.exe', got '{exe_path.name}': {exe_path}"
        )

    resolved = exe_path.resolve()
    if resolved.name.casefold() != "ras.exe":
        raise ValueError(
            "Resolved HEC-RAS executable must be named 'Ras.exe', "
            f"got '{resolved.name}': {resolved}"
        )
    folder_name = resolved.parent.name
    folder_version = _derive_version_from_folder(folder_name)
    pe_raw = _read_pe_version_windows(resolved)

    version: str
    if pe_raw:
        if _is_prerelease_label(pe_raw):
            version = pe_raw.strip()
        else:
            pe_norm = _normalize_numeric_version(pe_raw)
            if (
                folder_version
                and _is_prerelease_label(folder_version)
                and pe_norm
                and _same_major_minor(pe_norm, folder_version)
            ):
                # Keep "6.7 Beta 5" when PE only stores "6.7.0.0".
                version = folder_version
            else:
                version = pe_norm or folder_version or folder_name or "unknown"
    elif folder_version:
        version = folder_version
    else:
        version = folder_name or "unknown"

    return RasInstallation(
        exe=resolved,
        version=version,
        is_prerelease=_is_prerelease_label(version),
        source=source,
    )


def _same_major_minor(ver_a: str, ver_b: str) -> bool:
    ma = _NUMERIC_VERSION_RE.search(ver_a)
    mb = _NUMERIC_VERSION_RE.search(ver_b)
    if ma is None or mb is None:
        return False
    return int(ma.group(1)) == int(mb.group(1)) and int(ma.group(2)) == int(mb.group(2))


def _scan_root_for_ras(root: Path) -> list[Path]:
    """Find ``Ras.exe`` candidates directly under version subdirectories of ``root``."""
    found: list[Path] = []
    if not root.is_dir():
        return found
    try:
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            candidate = child / "Ras.exe"
            if candidate.is_file():
                found.append(candidate)
    except OSError as exc:
        logger.debug("Skipping unreadable HEC-RAS root %s: %s", root, exc)
    return found


def discover_installations(
    extra_paths: Iterable[Path] | None = None,
    *,
    search_roots: Iterable[Path] | None = None,
) -> list[RasInstallation]:
    """Discover installed HEC-RAS ``Ras.exe`` binaries, sorted newest stable first.

    Combines ``ras_commander``'s registry/filesystem discovery with standard
    Windows installation roots and any user-supplied ``extra_paths``.
    """
    candidates: list[tuple[Path, str]] = []

    if search_roots is None:
        try:
            discovered = RasUtils.discover_ras_versions()
            for _ver, exe_path in discovered.items():
                p = Path(exe_path)
                if p.is_file() and p.name.casefold() == "ras.exe":
                    candidates.append((p, "ras_commander"))
        except Exception as exc:
            logger.debug("RasUtils.discover_ras_versions failed: %s", exc)

        roots_to_scan: Iterable[Path] = (
            _DEFAULT_WINDOWS_SEARCH_ROOTS if sys.platform == "win32" else ()
        )
    else:
        roots_to_scan = search_roots

    for root in roots_to_scan:
        for exe in _scan_root_for_ras(Path(root)):
            candidates.append((exe, "filesystem"))

    if extra_paths is not None:
        for raw_path in extra_paths:
            p = Path(raw_path)
            if p.is_dir():
                p = p / "Ras.exe"
            if p.is_file() and p.name.casefold() == "ras.exe":
                candidates.append((p, "custom"))

    seen: set[str] = set()
    installations: list[RasInstallation] = []

    for exe_path, source in candidates:
        try:
            resolved = exe_path.resolve()
        except OSError:
            continue
        key = os.path.normcase(str(resolved))
        if key in seen:
            continue
        seen.add(key)

        try:
            installations.append(identify_installation(resolved, source=source))
        except (FileNotFoundError, ValueError, OSError) as exc:
            logger.debug("Skipping candidate %s: %s", resolved, exc)

    installations.sort(key=_version_sort_key)
    return installations


def check_tcu(exe: Path, version: str) -> tuple[bool, str]:
    """Run a read-only HEC-RAS Terms & Conditions for Use (TCU) preflight check.

    Never accepts terms, writes to the registry, or opens the HEC-RAS GUI.
    Fails closed (returns ``False``) whenever TCU acceptance is missing or
    cannot be verified so headless runs cannot hang on a hidden modal dialog.
    """
    exe_path = Path(exe)
    ver_label = version.strip() if version else exe_path.parent.name or "unknown"

    if not exe_path.is_file():
        return (
            False,
            f"HEC-RAS {ver_label} executable not found at {exe_path}. "
            "Verify the selected installation before launching.",
        )

    try:
        status = RasTcu.status(ras_version=str(exe_path.resolve()))
    except Exception as exc:
        logger.warning("Read-only TCU status check failed for %s: %s", exe_path, exc)
        return (
            False,
            f"Could not verify HEC-RAS {ver_label} Terms & Conditions status ({exc}). "
            f"Launch halted: open {exe_path} manually and accept Terms & Conditions first.",
        )

    resolved_ver = version.strip() or status.version or ver_label

    if status.accepted is True:
        return (
            True,
            f"HEC-RAS {resolved_ver} Terms & Conditions accepted ({status.reason}).",
        )

    if status.accepted is False:
        return (
            False,
            f"HEC-RAS {resolved_ver} Terms & Conditions for Use have NOT been accepted "
            f"({status.reason}). Launch halted to prevent a headless GUI hang: open "
            f"{exe_path} in HEC-RAS and click 'I Agree' for this Windows user account.",
        )

    # status.accepted is None -> unknown / unverifiable: HALT (fail-closed).
    return (
        False,
        f"HEC-RAS {resolved_ver} Terms & Conditions status is unknown/unverifiable "
        f"({status.reason}). Launch halted: open {exe_path} manually and confirm "
        "Terms & Conditions acceptance before running headless batches.",
    )


class _InstallationEntry(Protocol):
    exe: Path
    version: str


RasInstallationT = TypeVar("RasInstallationT", bound=_InstallationEntry)


@dataclass(frozen=True)
class ProjectSavedVersion:
    """Saved HEC-RAS program version metadata detected from a project."""

    version: str | None
    raw_version: str | None = None
    source: str = "unavailable"
    source_file: Path | None = None
    is_prerelease: bool = False


@dataclass(frozen=True)
class ProjectVersionChoice(Generic[RasInstallationT]):
    """Selected local HEC-RAS installation and human-readable reason for a project."""

    installation: RasInstallationT | None
    saved_version: ProjectSavedVersion
    matched: bool
    reason: str


def _read_text_safe(path: Path) -> str | None:
    """Read a HEC-RAS plain-text file with UTF-8/Windows-1252/Latin-1 fallback."""
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
        except OSError:
            return None
    return None


def _normalize_version(raw: str) -> str | None:
    """Normalize a HEC-RAS version string via ``ras_commander`` idempotently."""
    normalized = normalize_program_version(raw)
    if normalized is None:
        return None
    return normalize_program_version(normalized) or normalized


def _parse_declared_program_version(raw: str | None) -> tuple[str | None, str | None, bool]:
    """Normalize a declared ``Program Version=`` value, preserving prerelease labels."""
    if raw is None:
        return (None, None, False)
    cleaned = raw.strip()
    if not cleaned:
        return (None, None, False)
    normalized = _normalize_version(cleaned)
    if normalized is None:
        return (None, None, False)
    if _is_prerelease_label(cleaned):
        return (cleaned, cleaned, True)
    return (normalized, cleaned, False)


def _normalize_local_plan_suffix(raw: str) -> str | None:
    """Accept only strict local plan suffixes like ``p01`` (never paths or executables)."""
    cleaned = raw.strip()
    if not _LOCAL_PLAN_SUFFIX_RE.fullmatch(cleaned):
        return None
    return cleaned.lower()


def _resolve_local_sibling_plan(project_prj: Path, suffix: str) -> Path | None:
    """Resolve a strict same-stem local sibling ``.p##`` file inside ``project_prj.parent``."""
    normalized = _normalize_local_plan_suffix(suffix)
    if normalized is None:
        return None
    try:
        project_dir = project_prj.parent.resolve()
    except OSError:
        return None
    candidate = project_prj.with_name(f"{project_prj.stem}.{normalized}")
    try:
        if not candidate.is_file():
            return None
        resolved = candidate.resolve()
        if resolved.parent != project_dir or not resolved.is_file():
            return None
    except OSError:
        return None
    return candidate


def _read_declared_program_version_from_file(path: Path) -> tuple[str | None, str | None, bool]:
    text = _read_text_safe(path)
    if text is None:
        return (None, None, False)
    lines = _split_ras_records(text, keepends=False)
    return _parse_declared_program_version(RasPlan._declared_program_version(lines))


def detect_project_saved_version(project_prj: Path) -> ProjectSavedVersion:
    """Determine the HEC-RAS version last saved with ``project_prj`` (read-only).

    Precedence:
    1. Explicit ``Program Version=`` in the ``.prj`` file (ignoring description text).
    2. ``Current Plan=p##`` -> same-stem local sibling ``.p##`` ``Program Version=``.
    3. Most recently modified listed ``Plan File=p##`` sibling with a valid ``Program Version=``.
    """
    prj_path = Path(project_prj)
    text = _read_text_safe(prj_path)
    if text is None:
        return ProjectSavedVersion(version=None, source="unavailable")

    lines = _split_ras_records(text, keepends=False)

    prj_ver, prj_raw, prj_pre = _parse_declared_program_version(
        RasPlan._declared_program_version(lines)
    )
    if prj_ver is not None:
        return ProjectSavedVersion(
            version=prj_ver,
            raw_version=prj_raw,
            source="project",
            source_file=prj_path,
            is_prerelease=prj_pre,
        )

    current_plan_suffix: str | None = None
    listed_plan_suffixes: list[str] = []
    seen_suffixes: set[str] = set()
    for _, key, raw_value in _iter_plan_key_lines(lines):
        if key == "Current Plan" and current_plan_suffix is None:
            current_plan_suffix = _normalize_local_plan_suffix(raw_value)
        elif key == "Plan File":
            suffix = _normalize_local_plan_suffix(raw_value)
            if suffix is not None and suffix not in seen_suffixes:
                seen_suffixes.add(suffix)
                listed_plan_suffixes.append(suffix)

    if current_plan_suffix is not None:
        current_plan_path = _resolve_local_sibling_plan(prj_path, current_plan_suffix)
        if current_plan_path is not None:
            plan_ver, plan_raw, plan_pre = _read_declared_program_version_from_file(
                current_plan_path
            )
            if plan_ver is not None:
                return ProjectSavedVersion(
                    version=plan_ver,
                    raw_version=plan_raw,
                    source="current_plan",
                    source_file=current_plan_path,
                    is_prerelease=plan_pre,
                )

    best_candidate: tuple[int, int, Path, str, str | None, bool] | None = None
    for idx, suffix in enumerate(listed_plan_suffixes):
        if suffix == current_plan_suffix:
            continue
        plan_path = _resolve_local_sibling_plan(prj_path, suffix)
        if plan_path is None:
            continue
        try:
            mtime_ns = plan_path.stat().st_mtime_ns
        except OSError:
            continue
        plan_ver, plan_raw, plan_pre = _read_declared_program_version_from_file(plan_path)
        if plan_ver is None:
            continue
        candidate = (mtime_ns, idx, plan_path, plan_ver, plan_raw, plan_pre)
        if best_candidate is None or (candidate[0], candidate[1]) > (
            best_candidate[0],
            best_candidate[1],
        ):
            best_candidate = candidate

    if best_candidate is not None:
        _, _, plan_path, plan_ver, plan_raw, plan_pre = best_candidate
        return ProjectSavedVersion(
            version=plan_ver,
            raw_version=plan_raw,
            source="latest_plan",
            source_file=plan_path,
            is_prerelease=plan_pre,
        )

    return ProjectSavedVersion(version=None, source="unavailable")


def _installation_key(exe: Path) -> str:
    try:
        resolved = exe.resolve()
    except OSError:
        resolved = exe
    return os.path.normcase(str(resolved))


def _is_stable_installation(inst: object) -> bool:
    version = str(getattr(inst, "version", "") or "")
    return not bool(getattr(inst, "is_prerelease", False)) and not _is_prerelease_label(version)


def _installation_sort_key(inst: _InstallationEntry) -> tuple[int, int, int, int, int, int, str]:
    return _version_sort_key(
        RasInstallation(
            exe=Path(inst.exe),
            version=str(inst.version or ""),
            is_prerelease=bool(getattr(inst, "is_prerelease", False)),
        )
    )


def _format_saved_version_source(saved: ProjectSavedVersion) -> str:
    if saved.source == "project" and saved.source_file is not None:
        return saved.source_file.name
    if saved.source == "current_plan" and saved.source_file is not None:
        return f"current plan {saved.source_file.name}"
    if saved.source == "latest_plan" and saved.source_file is not None:
        return f"most recently modified plan {saved.source_file.name}"
    return "project metadata"


def choose_installation_for_project(
    project_prj: Path,
    installations: Iterable[RasInstallationT],
    *,
    preferred: RasInstallationT | None = None,
) -> ProjectVersionChoice[RasInstallationT]:
    """Choose an installed local HEC-RAS executable for ``project_prj``.

    Selects an exact installed stable release (including patch) matching the
    version last saved with the project when available. Otherwise retains
    ``preferred`` (if present in ``installations``) or falls back to the newest
    installed stable release, avoiding silent prerelease selection.
    """
    saved = detect_project_saved_version(project_prj)
    install_list = list(installations)
    if not install_list:
        if saved.version is not None:
            src = _format_saved_version_source(saved)
            reason = (
                f"Project saved with HEC-RAS {saved.version} (from {src}), "
                "but no HEC-RAS installation is available."
            )
        else:
            reason = (
                "Project has no saved HEC-RAS version metadata and no "
                "HEC-RAS installation is available."
            )
        return ProjectVersionChoice(
            installation=None,
            saved_version=saved,
            matched=False,
            reason=reason,
        )

    preferred_match: RasInstallationT | None = None
    if preferred is not None:
        pref_key = _installation_key(preferred.exe)
        for inst in install_list:
            if _installation_key(inst.exe) == pref_key:
                preferred_match = inst
                break

    stable_installs = sorted(
        (inst for inst in install_list if _is_stable_installation(inst)),
        key=_installation_sort_key,
    )

    if saved.version is not None and not saved.is_prerelease:
        exact_matches = [
            inst
            for inst in stable_installs
            if _normalize_version(inst.version) == saved.version
        ]
        if exact_matches:
            chosen = (
                preferred_match
                if preferred_match is not None
                and any(inst is preferred_match for inst in exact_matches)
                else exact_matches[0]
            )
            src = _format_saved_version_source(saved)
            return ProjectVersionChoice(
                installation=chosen,
                saved_version=saved,
                matched=True,
                reason=(
                    f"Auto-selected HEC-RAS {chosen.version} to match project saved "
                    f"version {saved.version} (from {src})."
                ),
            )

    if preferred_match is not None:
        fallback: RasInstallationT | None = preferred_match
        used_preferred = True
    elif stable_installs:
        fallback = stable_installs[0]
        used_preferred = False
    else:
        fallback = None
        used_preferred = False

    if saved.version is not None:
        src = _format_saved_version_source(saved)
        if fallback is not None:
            fallback_desc = (
                f"kept preferred HEC-RAS {fallback.version}"
                if used_preferred
                else f"using newest stable HEC-RAS {fallback.version}"
            )
            reason = (
                f"Project saved with HEC-RAS {saved.version} (from {src}), which is not "
                f"installed as a stable release; {fallback_desc}."
            )
        else:
            reason = (
                f"Project saved with HEC-RAS {saved.version} (from {src}), but no "
                "matching stable HEC-RAS installation is available."
            )
    else:
        if fallback is not None:
            fallback_desc = (
                f"kept preferred HEC-RAS {fallback.version}"
                if used_preferred
                else f"using newest stable HEC-RAS {fallback.version}"
            )
            reason = f"Project has no saved HEC-RAS version metadata; {fallback_desc}."
        else:
            reason = (
                "Project has no saved HEC-RAS version metadata and no stable "
                "HEC-RAS installation is available."
            )

    return ProjectVersionChoice(
        installation=fallback,
        saved_version=saved,
        matched=False,
        reason=reason,
    )
