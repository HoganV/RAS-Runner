# -*- mode: python ; coding: utf-8 -*-
"""Internal PyInstaller layout embedded by build_launcher.py."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

REPO_ROOT = Path(SPECPATH).resolve().parent
SRC_DIR = REPO_ROOT / "src"
BUILD_DIR = REPO_ROOT / "build"
INIT_FILE = SRC_DIR / "ras_parallel_runner" / "__init__.py"
ICON_FILE = REPO_ROOT / "packaging" / "assets" / "ras_parallel_runner.ico"


def _read_version() -> str:
    text = INIT_FILE.read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not match:
        raise RuntimeError(f"Unable to read __version__ from {INIT_FILE}")
    return match.group(1)


def _version_tuple(version: str) -> tuple[int, int, int, int]:
    numeric = [int(part) for part in re.findall(r"\d+", version)[:4]]
    while len(numeric) < 4:
        numeric.append(0)
    return (numeric[0], numeric[1], numeric[2], numeric[3])


def _build_windows_version_info(version: str):
    if sys.platform != "win32":
        return None
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VarFileInfo,
        VarStruct,
        VSVersionInfo,
    )

    vt = _version_tuple(version)
    return VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=vt,
            prodvers=vt,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "RAS Parallel Runner"),
                            StringStruct("FileDescription", "RAS Parallel Runner"),
                            StringStruct("FileVersion", version),
                            StringStruct("InternalName", "RasParallelRunner"),
                            StringStruct("OriginalFilename", "RasParallelRunner.exe"),
                            StringStruct("ProductName", "RAS Parallel Runner"),
                            StringStruct("ProductVersion", version),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ],
    )


def _ensure_notices_file() -> Path:
    notices_path = BUILD_DIR / "THIRD_PARTY_NOTICES.txt"
    if not notices_path.is_file():
        spec = importlib.util.spec_from_file_location(
            "generate_notices", Path(SPECPATH) / "generate_notices.py"
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not load packaging/generate_notices.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.generate_notices(notices_path)
    return notices_path


def _collect_qt_plugins() -> list[tuple[str, str]]:
    """Explicitly collect required PySide6 plugins (including qwindows & qoffscreen)."""
    import PySide6

    plugins_root = Path(PySide6.__file__).resolve().parent / "plugins"
    collected: list[tuple[str, str]] = []
    for subdir in ("platforms", "styles", "imageformats", "iconengines"):
        folder = plugins_root / subdir
        if not folder.is_dir():
            continue
        for dll in folder.glob("*.dll"):
            collected.append((str(dll), f"PySide6/plugins/{subdir}"))
    return collected


APP_VERSION = _read_version()
NOTICES_FILE = _ensure_notices_file()
VERSION_INFO = _build_windows_version_info(APP_VERSION)

datas: list[tuple[str, str]] = [
    (str(NOTICES_FILE), "."),
]
if ICON_FILE.is_file():
    datas.append((str(ICON_FILE), "assets"))
binaries: list[tuple[str, str]] = []
hiddenimports: list[str] = []

repo_license = REPO_ROOT / "LICENSE"
if repo_license.is_file():
    datas.append((str(repo_license), "."))

_BLOCKED_PROJECT_DIST_INFO_FILES = frozenset(
    {"direct_url.json", "uv_cache.json", "uv_build.json"}
)


def _copy_sanitized_project_metadata(dist_name: str) -> list[tuple[str, str]]:
    """Copy project ``.dist-info`` metadata while excluding local editable/uv files."""
    collected: list[tuple[str, str]] = []
    for src, dst in copy_metadata(dist_name):
        src_path = Path(src)
        if src_path.is_dir():
            for item in sorted(src_path.rglob("*")):
                if not item.is_file():
                    continue
                if item.name.lower() in _BLOCKED_PROJECT_DIST_INFO_FILES:
                    continue
                rel_parent = item.parent.relative_to(src_path)
                target_dir = dst if str(rel_parent) == "." else str(Path(dst) / rel_parent)
                collected.append((str(item), target_dir))
        elif src_path.name.lower() not in _BLOCKED_PROJECT_DIST_INFO_FILES:
            collected.append((src, dst))
    return collected


def _is_blocked_project_dist_info_data(entry: tuple[str, ...]) -> bool:
    dest = Path(entry[0])
    parent_name = dest.parent.name.lower()
    return (
        parent_name.startswith("ras_parallel_runner-")
        and parent_name.endswith(".dist-info")
        and dest.name.lower() in _BLOCKED_PROJECT_DIST_INFO_FILES
    )


# Package metadata for importlib.metadata.version(...) lookups at runtime.
datas += _copy_sanitized_project_metadata("ras-parallel-runner")
for dist_name in (
    "ras-commander",
    "h5py",
    "psutil",
    "PySide6",
):
    datas += copy_metadata(dist_name)

# Collect all submodules of our own package so engine/ui/models remain self-maintaining.
hiddenimports += collect_submodules("ras_parallel_runner")
datas += collect_data_files(
    "ras_parallel_runner", includes=["ui/baxter_upper.png", "Cleanup-RasParallelRunner.ps1"]
)

# Collect ras_commander lazy submodules + bundled templates/guides/helpers.
hiddenimports += collect_submodules("ras_commander")
datas += collect_data_files("ras_commander")
# The cluster submission API reads the launcher source as a file, outside the PYZ.
datas += collect_data_files(
    "ras_commander", include_py_files=True, includes=["remote/portable_slurm_launcher.py"]
)

# Native accelerator packages declared by ras_commander.
for pkg in ("ras_commander_fast_hdf", "taudem_fast"):
    pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_bins
    hiddenimports += pkg_hidden

# HDF5 / h5py Cython extensions and HDF5 DLLs (exclude h5py test suite).
hiddenimports += collect_submodules(
    "h5py",
    filter=lambda name: not name.startswith("h5py.tests"),
)
binaries += collect_dynamic_libs("h5py")

# Timezone database used by pandas / python-dateutil.
datas += collect_data_files("tzdata")

# Explicit pywin32 modules needed by ras_commander Windows compute/watchdog/cancellation.
hiddenimports += [
    "pywintypes",
    "pythoncom",
    "win32api",
    "win32com",
    "win32com.client",
    "win32con",
    "win32event",
    "win32gui",
    "win32job",
    "win32process",
    "win32security",
]

# Guarantee Qt platform plugins (qwindows.dll, qoffscreen.dll, etc.).
binaries += _collect_qt_plugins()

# Exclude unused heavyweight Qt addons and dev-only libraries.
excludes = [
    "PySide6.Qt3DAnimation",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DLogic",
    "PySide6.Qt3DRender",
    "PySide6.QtAsyncio",
    "PySide6.QtBluetooth",
    "PySide6.QtCharts",
    "PySide6.QtConcurrent",
    "PySide6.QtDataVisualization",
    "PySide6.QtDBus",
    "PySide6.QtDesigner",
    "PySide6.QtGraphs",
    "PySide6.QtGraphsWidgets",
    "PySide6.QtHelp",
    "PySide6.QtHttpServer",
    "PySide6.QtLocation",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtNfc",
    "PySide6.QtOpcUa",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtPositioning",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuick3D",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuickWidgets",
    "PySide6.QtRemoteObjects",
    "PySide6.QtScxml",
    "PySide6.QtSensors",
    "PySide6.QtSerialBus",
    "PySide6.QtSerialPort",
    "PySide6.QtSpatialAudio",
    "PySide6.QtSql",
    "PySide6.QtStateMachine",
    "PySide6.QtTest",
    "PySide6.QtTextToSpeech",
    "PySide6.QtUiTools",
    "PySide6.QtVirtualKeyboard",
    "PySide6.QtWebChannel",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebSockets",
    "PySide6.QtWebView",
    "pytest",
    "_pytest",
    "ruff",
    "tkinter",
    "IPython",
    "jupyter",
]

a = Analysis(
    [str(Path(SPECPATH) / "entrypoint.py")],
    pathex=[str(SRC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# Strip unused heavyweight Qt6 DLLs if pulled in transitively by PyInstaller hooks.
_BLOCKED_QT_DLL_PREFIXES = (
    "qt6webengine",
    "qt6pdf",
    "qt6qml",
    "qt6quick",
    "qt63d",
    "qt6multimedia",
    "qt6designer",
    "qt6charts",
    "qt6graphs",
    "qt6datavisualization",
    "qt6virtualkeyboard",
    "qt6bluetooth",
    "qt6sensors",
    "qt6location",
    "qt6positioning",
    "qt6spatialaudio",
    "qt6texttospeech",
)

a.binaries = [
    entry
    for entry in a.binaries
    if not Path(entry[0]).name.lower().startswith(_BLOCKED_QT_DLL_PREFIXES)
]

# PyInstaller can resolve OpenSSL from another application on the build PC's
# PATH. Same-named DLLs can lack symbols required by this Python's _ssl.pyd.
if sys.platform == "win32":
    import _ssl

    python_dirs = (Path(_ssl.__file__).resolve().parent, Path(sys.base_prefix))
    for i, (dest, source, kind) in enumerate(a.binaries):
        if not dest.lower().startswith(("libssl-", "libcrypto-")):
            continue
        library = next((folder / dest for folder in python_dirs if (folder / dest).is_file()), None)
        if library is None:
            raise RuntimeError(f"Cannot find Python's own {dest} for {_ssl.__file__}")
        a.binaries[i] = (dest, str(library), kind)

a.datas = [
    entry for entry in a.datas if not _is_blocked_project_dist_info_data(entry)
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="RasParallelRunner",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_FILE) if ICON_FILE.is_file() else None,
    version=VERSION_INFO,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="RasParallelRunner",
)
