"""Unit tests for HEC-RAS discovery, version identification, and read-only TCU preflight."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ras_parallel_runner.engine import ras_discovery
from ras_parallel_runner.engine.ras_discovery import (
    RasInstallation,
    check_tcu,
    discover_installations,
    identify_installation,
)


def _create_fake_ras_exe(root: Path, folder_name: str) -> Path:
    exe = root / folder_name / "Ras.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ_SYNTHETIC_RAS_EXE")
    return exe


def test_identify_installation_uses_folder_fallback_when_no_pe_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: None)

    exe_stable = _create_fake_ras_exe(tmp_path, "6.6")
    inst = identify_installation(exe_stable)
    assert inst == RasInstallation(
        exe=exe_stable.resolve(),
        version="6.6",
        is_prerelease=False,
        source="custom",
    )

    exe_beta = _create_fake_ras_exe(tmp_path, "6.7 Beta 5")
    inst_beta = identify_installation(exe_beta)
    assert inst_beta.version == "6.7 Beta 5"
    assert inst_beta.is_prerelease is True


def test_identify_installation_pe_metadata_normalization_and_beta_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PE reports "6.60.0.0" -> normalized to "6.6"
    exe_66 = _create_fake_ras_exe(tmp_path, "CustomInstall")
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: "6.60.0.0")
    inst_66 = identify_installation(exe_66)
    assert inst_66.version == "6.6"
    assert inst_66.is_prerelease is False

    # PE reports numeric "6.7.0.0" while folder explicitly says "6.7 Beta 5"
    exe_beta = _create_fake_ras_exe(tmp_path, "6.7 Beta 5")
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: "6.7.0.0")
    inst_beta = identify_installation(exe_beta)
    assert inst_beta.version == "6.7 Beta 5"
    assert inst_beta.is_prerelease is True

    # PE reports patch version "6.4.1.0" -> "6.4.1"
    exe_641 = _create_fake_ras_exe(tmp_path, "RAS641")
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: "6.4.1.0")
    assert identify_installation(exe_641).version == "6.4.1"


def test_identify_installation_missing_directory_or_non_ras_exe_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: None)

    with pytest.raises(FileNotFoundError):
        identify_installation(tmp_path / "missing" / "Ras.exe")

    with pytest.raises(ValueError):
        identify_installation(tmp_path)

    # Reject arbitrary executables not named Ras.exe
    other_exe = tmp_path / "6.6" / "notepad.exe"
    other_exe.parent.mkdir(parents=True, exist_ok=True)
    other_exe.write_bytes(b"MZ_OTHER_EXE")
    with pytest.raises(ValueError, match="Ras.exe"):
        identify_installation(other_exe)

    # Accept case-insensitive ras.exe naming
    lower_ras = tmp_path / "6.5" / "ras.exe"
    lower_ras.parent.mkdir(parents=True, exist_ok=True)
    lower_ras.write_bytes(b"MZ_LOWER_RAS")
    inst = identify_installation(lower_ras)
    assert inst.version == "6.5"
    assert inst.exe == lower_ras.resolve()


def test_discover_installations_ignores_non_ras_extra_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: None)

    exe_66 = _create_fake_ras_exe(tmp_path, "6.6")
    arbitrary_exe = tmp_path / "tools" / "cmd.exe"
    arbitrary_exe.parent.mkdir(parents=True, exist_ok=True)
    arbitrary_exe.write_bytes(b"MZ_ARBITRARY")

    found = discover_installations(
        extra_paths=[arbitrary_exe, exe_66],
        search_roots=[],
    )
    assert [i.exe for i in found] == [exe_66.resolve()]


def test_discover_installations_sorts_newest_stable_first_and_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: None)

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    exe_641 = _create_fake_ras_exe(root_a, "6.4.1")
    exe_66 = _create_fake_ras_exe(root_a, "6.6")
    exe_beta = _create_fake_ras_exe(root_a, "6.7 Beta 5")
    exe_65 = _create_fake_ras_exe(root_b, "6.5")
    exe_rc = _create_fake_ras_exe(root_b, "7.0.1 RC 1")

    # Pass exe_66 again via extra_paths (both file and parent dir) to verify dedup
    found = discover_installations(
        extra_paths=[exe_66, exe_66.parent],
        search_roots=[root_a, root_b],
    )

    assert [i.version for i in found] == [
        "6.6",
        "6.5",
        "6.4.1",
        "7.0.1 RC 1",
        "6.7 Beta 5",
    ]
    assert [i.exe for i in found] == [
        exe_66.resolve(),
        exe_65.resolve(),
        exe_641.resolve(),
        exe_rc.resolve(),
        exe_beta.resolve(),
    ]
    assert [i.is_prerelease for i in found] == [False, False, False, True, True]


def test_discover_installations_uses_ras_commander_discovery_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ras_discovery, "_read_pe_version_windows", lambda _exe: None)
    monkeypatch.setattr(ras_discovery, "_DEFAULT_WINDOWS_SEARCH_ROOTS", ())

    exe_66 = _create_fake_ras_exe(tmp_path, "6.6")
    monkeypatch.setattr(
        ras_discovery.RasUtils,
        "discover_ras_versions",
        staticmethod(lambda: {"6.6": str(exe_66)}),
    )

    found = discover_installations()
    assert len(found) == 1
    assert found[0].exe == exe_66.resolve()
    assert found[0].version == "6.6"
    assert found[0].source == "ras_commander"


def test_check_tcu_accepted_unaccepted_unknown_and_never_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _create_fake_ras_exe(tmp_path, "6.6")

    def _forbid_accept(*_args, **_kwargs):
        raise AssertionError("check_tcu must NEVER call RasTcu.accept")

    monkeypatch.setattr(ras_discovery.RasTcu, "accept", staticmethod(_forbid_accept))

    # Accepted -> True
    monkeypatch.setattr(
        ras_discovery.RasTcu,
        "status",
        staticmethod(
            lambda **_kw: SimpleNamespace(accepted=True, version="6.6", reason="accepted")
        ),
    )
    ok, msg = check_tcu(exe, "6.6")
    assert ok is True
    assert "accepted" in msg.lower()

    # Explicitly unaccepted -> False (HALT)
    monkeypatch.setattr(
        ras_discovery.RasTcu,
        "status",
        staticmethod(
            lambda **_kw: SimpleNamespace(
                accepted=False, version="6.6", reason="unaccepted-vb6-subtree"
            )
        ),
    )
    ok, msg = check_tcu(exe, "6.6")
    assert ok is False
    assert "NOT been accepted" in msg
    assert "I Agree" in msg

    # Unknown / None -> False (fail-closed HALT)
    monkeypatch.setattr(
        ras_discovery.RasTcu,
        "status",
        staticmethod(
            lambda **_kw: SimpleNamespace(
                accepted=None, version="6.6", reason="version-unresolved"
            )
        ),
    )
    ok, msg = check_tcu(exe, "6.6")
    assert ok is False
    assert "unknown" in msg.lower()

    # Exception in RasTcu.status -> False (fail-closed HALT)
    def _boom(**_kw):
        raise RuntimeError("registry denied")

    monkeypatch.setattr(ras_discovery.RasTcu, "status", staticmethod(_boom))
    ok, msg = check_tcu(exe, "6.6")
    assert ok is False
    assert "registry denied" in msg

    # Missing executable -> False
    ok, msg = check_tcu(tmp_path / "missing" / "Ras.exe", "6.6")
    assert ok is False
    assert "not found" in msg.lower()


def test_read_pe_version_windows_reads_python_executable() -> None:
    """Verify ctypes version.dll PE parsing works on a real Windows binary (read-only)."""
    if sys.platform != "win32":
        pytest.skip("Windows-only PE version test")

    # Virtualenv launchers (e.g. uv shims) omit PE VERSIONINFO; inspect the base CPython binary.
    python_pe = Path(sys.base_prefix) / "python.exe"
    if not python_pe.is_file():
        python_pe = Path(getattr(sys, "_base_executable", sys.executable))

    ver = ras_discovery._read_pe_version_windows(python_pe)
    expected_prefix = f"{sys.version_info.major}.{sys.version_info.minor}."
    assert ver is not None
    assert ver.startswith(expected_prefix), (
        f"Expected PE version starting with {expected_prefix!r}, got {ver!r} from {python_pe}"
    )
