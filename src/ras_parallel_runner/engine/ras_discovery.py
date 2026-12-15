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

from ras_commander.RasTcu import RasTcu
from ras_commander.RasUtils import RasUtils

logger = logging.getLogger(__name__)

_PRERELEASE_RE = re.compile(
    r"\b(alpha|beta|rc|preview|pre|dev)(?:[\s._-]*(\d+))?\b",
    re.IGNORECASE,
)
_NUMERIC_VERSION_RE = re.compile(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?")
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
