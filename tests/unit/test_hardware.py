"""Unit tests for hardware detection and CPU/RAM budgeting."""

from __future__ import annotations

import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

from ras_parallel_runner.engine import hardware
from ras_parallel_runner.engine.hardware import (
    HardwareInfo,
    _parse_cpu_set_buffer,
    assess_budget,
    detect_hardware,
    disjoint_affinity_masks,
    validate_disjoint_affinity_masks,
)


def _make_cpu_set_record(
    cpu_id: int,
    core_index: int,
    efficiency_class: int,
    *,
    group: int = 0,
    logical_index: int = 0,
    flags: int = 0,
) -> bytes:
    """Build a synthetic 32-byte SYSTEM_CPU_SET_INFORMATION record."""
    header = struct.pack("<II", 32, 0)  # Size=32, Type=CpuSetInformation(0)
    body = struct.pack(
        "<IHBBBBBB",
        cpu_id,
        group,
        logical_index,
        core_index,
        0,  # LastLevelCacheIndex
        0,  # NumaNodeIndex
        efficiency_class,
        flags,
    )
    return header + body + b"\x00" * (32 - len(header) - len(body))


def test_parse_cpu_set_buffer_hybrid_topology() -> None:
    # 2 P-cores (2 SMT threads each, eff=1) + 4 E-cores (1 thread each, eff=0)
    records = [
        _make_cpu_set_record(256, core_index=0, efficiency_class=1, logical_index=0),
        _make_cpu_set_record(257, core_index=0, efficiency_class=1, logical_index=1),
        _make_cpu_set_record(258, core_index=1, efficiency_class=1, logical_index=2),
        _make_cpu_set_record(259, core_index=1, efficiency_class=1, logical_index=3),
        _make_cpu_set_record(260, core_index=2, efficiency_class=0, logical_index=4),
        _make_cpu_set_record(261, core_index=3, efficiency_class=0, logical_index=5),
        _make_cpu_set_record(262, core_index=4, efficiency_class=0, logical_index=6),
        _make_cpu_set_record(263, core_index=5, efficiency_class=0, logical_index=7),
    ]
    p_cores, e_cores = _parse_cpu_set_buffer(b"".join(records))
    assert (p_cores, e_cores) == (2, 4)


def test_parse_cpu_set_buffer_homogeneous_returns_none() -> None:
    records = [
        _make_cpu_set_record(256, core_index=0, efficiency_class=0, logical_index=0),
        _make_cpu_set_record(257, core_index=1, efficiency_class=0, logical_index=1),
    ]
    assert _parse_cpu_set_buffer(b"".join(records)) == (None, None)


def _mock_windows_topology(
    monkeypatch: pytest.MonkeyPatch, raw: bytes, allowed: list[int]
) -> None:
    monkeypatch.setattr(hardware, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(hardware, "_read_windows_cpu_sets", lambda: raw)
    monkeypatch.setattr(
        hardware.psutil, "Process", lambda: SimpleNamespace(cpu_affinity=lambda: allowed)
    )


def test_windows_disjoint_masks_prioritize_p_cores_and_use_logical_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = [
        _make_cpu_set_record(256, 0, 0, logical_index=1),
        _make_cpu_set_record(257, 1, 2, logical_index=3),
        _make_cpu_set_record(258, 1, 2, logical_index=18),
        _make_cpu_set_record(259, 2, 2, logical_index=6),
        _make_cpu_set_record(260, 2, 2, logical_index=23),
        _make_cpu_set_record(261, 3, 0, logical_index=9),
        _make_cpu_set_record(262, 4, 2, logical_index=11, flags=0b10),
    ]
    # CPU 3 is masked out; CPU 23 shares CPU 6's core; CPU 11 is OS-allocated.
    _mock_windows_topology(monkeypatch, b"".join(records), [23, 18, 11, 9, 6, 1])
    assert disjoint_affinity_masks(2, 1) == ((6,), (18,))
    assert disjoint_affinity_masks(2, 2) == ((6, 18), (1, 9))
    with pytest.raises(ValueError, match="requires 6 physical cores .* only 4"):
        disjoint_affinity_masks(3, 2)
    with pytest.raises(ValueError, match="overlap on a physical core"):
        validate_disjoint_affinity_masks(((6,), (23,)), 1)
    with pytest.raises(ValueError, match="processor ID 3 is unavailable"):
        validate_disjoint_affinity_masks(((3,),), 1)
    with pytest.raises(ValueError, match="contain 2 processor IDs"):
        validate_disjoint_affinity_masks(((6,),), 2)


def test_windows_disjoint_masks_reject_multiple_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = _make_cpu_set_record(256, 0, 0) + _make_cpu_set_record(257, 0, 0, group=1)
    _mock_windows_topology(monkeypatch, raw, [0])
    with pytest.raises(ValueError, match="multiple Windows processor groups"):
        disjoint_affinity_masks(1, 1)


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        (b"\x07\x00\x00\x00\x00\x00\x00\x00", "invalid Win32 CPU set record"),
        (_make_cpu_set_record(256, 0, 0, logical_index=1), "does not match"),
    ],
)
def test_windows_disjoint_masks_reject_unreliable_topology(
    monkeypatch: pytest.MonkeyPatch, raw: bytes, match: str
) -> None:
    _mock_windows_topology(monkeypatch, raw, [0])
    with pytest.raises(ValueError, match=match):
        disjoint_affinity_masks(1, 1)


def test_linux_disjoint_masks_use_cpuset_and_smt_topology(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(hardware, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(hardware, "_LINUX_CPU_ROOT", tmp_path)
    monkeypatch.setattr(hardware.os, "sched_getaffinity", lambda _pid: {5, 6, 9, 17}, raising=False)
    for cpu, siblings in {5: "1,5", 6: "6,17", 9: "8-9", 17: "6,17"}.items():
        topology = tmp_path / f"cpu{cpu}/topology"
        topology.mkdir(parents=True)
        (topology / "thread_siblings_list").write_text(siblings, encoding="ascii")
    assert disjoint_affinity_masks(3, 1) == ((5,), (6,), (9,))
    with pytest.raises(ValueError, match="requires 4 physical cores .* only 3"):
        disjoint_affinity_masks(2, 2)
    (tmp_path / "cpu17/topology/thread_siblings_list").write_text("17", encoding="ascii")
    with pytest.raises(ValueError, match="inconsistent Linux thread sibling topology"):
        disjoint_affinity_masks(1, 1)


def test_disjoint_masks_reject_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hardware, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(ValueError, match="platform 'darwin' is unsupported"):
        disjoint_affinity_masks(1, 1)


def test_detect_hardware_live_host_returns_valid_values() -> None:
    info = detect_hardware()
    assert isinstance(info, HardwareInfo)
    assert info.physical_cores >= 1
    assert info.logical_cores >= info.physical_cores
    assert info.total_ram_gb > 0.0
    assert 0.0 <= info.available_ram_gb <= info.total_ram_gb + 0.1


def test_detect_hardware_mocked_with_psutil_none_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hardware.psutil, "cpu_count", lambda logical=True: None)
    monkeypatch.setattr(hardware.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(
        hardware.psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=32 * 1024**3, available=20 * 1024**3),
    )
    monkeypatch.setattr(hardware, "_detect_hybrid_core_counts_windows", lambda: (4, 4))

    info = detect_hardware()
    assert info.physical_cores == 8
    assert info.logical_cores == 8
    assert info.total_ram_gb == pytest.approx(32.0)
    assert info.available_ram_gb == pytest.approx(20.0)
    assert info.is_hybrid_cpu is True
    assert info.recommended_core_cap == 7


def test_assess_budget_green_amber_red_transitions() -> None:
    info = HardwareInfo(
        physical_cores=8,
        logical_cores=16,
        available_ram_gb=24.0,
        total_ram_gb=32.0,
        p_cores=4,
        e_cores=4,
    )

    # Green: 2 x 3 = 6 <= 8 physical cores, 6 GB <= 80% of 24 GB
    level, msg = assess_budget(info, workers=2, cores=3, ram_per_worker_gb=3.0)
    assert level == "green"
    assert "6 solver cores" in msg
    assert "hybrid CPU (4P + 4E)" in msg

    # Green (exact physical cores): notes 0 spare cores
    level, msg = assess_budget(info, workers=2, cores=4, ram_per_worker_gb=3.0)
    assert level == "green"
    assert "leaving 0 physical cores spare" in msg

    # Amber via CPU hyper-threading: 3 x 4 = 12 > 8 physical, <= 16 logical
    level, msg = assess_budget(info, workers=3, cores=4, ram_per_worker_gb=3.0)
    assert level == "amber"
    assert "physical cores" in msg

    # Amber via RAM tight (> 80% and <= 95%): 7 * 3.0 = 21.0 GB = 87.5% of 24 GB
    level, msg = assess_budget(info, workers=7, cores=1, ram_per_worker_gb=3.0)
    assert level == "amber"
    assert "RAM tight" in msg

    # Red via CPU oversubscription: 5 x 4 = 20 > 16 logical
    level, msg = assess_budget(info, workers=5, cores=4, ram_per_worker_gb=2.0)
    assert level == "red"
    assert "CPU oversubscribed" in msg

    # Red via RAM oversubscription (> 95%): 8 * 3.0 = 24.0 GB = 100% of 24 GB
    level, msg = assess_budget(info, workers=8, cores=1, ram_per_worker_gb=3.0)
    assert level == "red"
    assert "RAM oversubscribed" in msg


def test_assess_budget_zero_available_ram_is_red() -> None:
    info = HardwareInfo(
        physical_cores=4,
        logical_cores=8,
        available_ram_gb=0.0,
        total_ram_gb=16.0,
    )
    level, msg = assess_budget(info, workers=1, cores=2, ram_per_worker_gb=3.0)
    assert level == "red"
    assert "No available RAM" in msg


@pytest.mark.parametrize(
    ("workers", "cores", "ram"),
    [(0, 2, 3.0), (2, 0, 3.0), (2, 2, -1.0)],
)
def test_assess_budget_invalid_args_raise(workers: int, cores: int, ram: float) -> None:
    info = HardwareInfo(4, 8, 16.0, 32.0)
    with pytest.raises(ValueError):
        assess_budget(info, workers=workers, cores=cores, ram_per_worker_gb=ram)
