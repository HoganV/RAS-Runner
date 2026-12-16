"""Hardware discovery and CPU/RAM budgeting."""

from __future__ import annotations

import ctypes
import logging
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

import psutil

logger = logging.getLogger(__name__)

_BYTES_PER_GB = float(1024**3)
_SEVERITY_ORDER = {"green": 0, "amber": 1, "red": 2}
_LINUX_CPU_ROOT = Path("/sys/devices/system/cpu")


@dataclass(frozen=True)
class HardwareInfo:
    """Detected host CPU and memory capabilities."""

    physical_cores: int
    logical_cores: int
    available_ram_gb: float
    total_ram_gb: float
    p_cores: int | None = None
    e_cores: int | None = None

    @property
    def is_hybrid_cpu(self) -> bool:
        """Return True if distinct P-core and E-core efficiency classes were detected."""
        return self.p_cores is not None and self.e_cores is not None and self.e_cores > 0

    @property
    def usable_physical_cores(self) -> int:
        """Return the usable physical core count (>= 1)."""
        return max(1, self.physical_cores)

    @property
    def recommended_core_cap(self) -> int:
        """Recommended total solver cores reserving 1 physical core for OS and GUI."""
        return max(1, self.usable_physical_cores - 1)


def _detect_hybrid_core_counts_windows() -> tuple[int | None, int | None]:
    """Detect P-core and E-core counts on Windows 11+ via GetSystemCpuSetInformation.

    Returns ``(p_cores, e_cores)`` for hybrid CPUs, or ``(None, None)`` when the
    CPU is homogeneous, non-Windows, or the Win32 API is unavailable.
    """
    if sys.platform != "win32":
        return None, None

    try:
        return _parse_cpu_set_buffer(_read_windows_cpu_sets())
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.debug("Hybrid CPU core detection skipped: %s", exc)
        return None, None


def _read_windows_cpu_sets() -> bytes:
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_cpu_sets = kernel32.GetSystemCpuSetInformation
    get_cpu_sets.argtypes = [
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
        wintypes.HANDLE,
        wintypes.ULONG,
    ]
    get_cpu_sets.restype = wintypes.BOOL

    returned_length = wintypes.ULONG(0)
    get_cpu_sets(None, 0, ctypes.byref(returned_length), None, 0)
    buf_size = returned_length.value
    if buf_size == 0:
        raise ctypes.WinError(ctypes.get_last_error())

    buffer = ctypes.create_string_buffer(buf_size)
    if not get_cpu_sets(buffer, buf_size, ctypes.byref(returned_length), None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return buffer.raw[: returned_length.value]


@dataclass(frozen=True)
class _WindowsCpuSet:
    group: int
    logical_index: int
    core_index: int
    efficiency_class: int
    flags: int


def _cpu_set_records(raw: bytes) -> list[_WindowsCpuSet]:
    records: list[_WindowsCpuSet] = []
    offset = 0
    while offset < len(raw):
        if offset + 8 > len(raw):
            raise ValueError("truncated Win32 CPU set header")
        size, info_type = struct.unpack_from("<II", raw, offset)
        if size < 8 or offset + size > len(raw):
            raise ValueError("invalid Win32 CPU set record size")
        if info_type == 0:
            if size < 20:
                raise ValueError("truncated Win32 CPU set record")
            (
                _cpu_id,
                group,
                logical_index,
                core_index,
                _llc_idx,
                _numa_idx,
                efficiency_class,
                flags,
            ) = struct.unpack_from("<IHBBBBBB", raw, offset + 8)
            records.append(
                _WindowsCpuSet(group, logical_index, core_index, efficiency_class, flags)
            )
        offset += size
    return records


def _parse_cpu_set_buffer(raw: bytes) -> tuple[int | None, int | None]:
    """Parse raw SYSTEM_CPU_SET_INFORMATION records into ``(p_cores, e_cores)``."""
    core_efficiency: dict[tuple[int, int], int] = {}
    for cpu in _cpu_set_records(raw):
        core_key = (cpu.group, cpu.core_index)
        core_efficiency[core_key] = max(core_efficiency.get(core_key, 0), cpu.efficiency_class)

    distinct_classes = set(core_efficiency.values())
    if len(distinct_classes) < 2:
        return None, None

    max_efficiency = max(distinct_classes)
    p_cores = sum(1 for eff in core_efficiency.values() if eff == max_efficiency)
    e_cores = sum(1 for eff in core_efficiency.values() if eff < max_efficiency)
    return p_cores, e_cores


def _windows_physical_cpus() -> dict[int, tuple[int, int]]:
    """Map available logical CPU IDs to (physical core, efficiency class)."""
    records = _cpu_set_records(_read_windows_cpu_sets())
    if any(cpu.group != 0 for cpu in records):
        raise ValueError("multiple Windows processor groups are unsupported by psutil affinity")
    available = set(psutil.Process().cpu_affinity())
    if any(not 0 <= cpu < ctypes.sizeof(ctypes.c_void_p) * 8 for cpu in available):
        raise ValueError("available processor IDs exceed the Windows affinity mask width")
    by_id = {cpu.logical_index: cpu for cpu in records}
    if len(by_id) != len(records) or not available.issubset(by_id):
        raise ValueError("Win32 CPU topology does not match the process affinity mask")
    return {
        cpu: (by_id[cpu].core_index, by_id[cpu].efficiency_class)
        for cpu in available
        # Bit 1 indicates a CPU allocated by the OS to a restricted set of processes.
        if not by_id[cpu].flags & 0b10
    }


def _linux_physical_cpus() -> dict[int, tuple[int, int]]:
    topology: dict[int, frozenset[int]] = {}
    for cpu in os.sched_getaffinity(0):
        # This list includes SMT siblings outside our cpuset; its first CPU is
        # a stable core identity even if that CPU is unavailable to the process.
        siblings = (_LINUX_CPU_ROOT / f"cpu{cpu}/topology/thread_siblings_list").read_text().strip()
        members: set[int] = set()
        for entry in siblings.split(","):
            first, _, last = entry.partition("-")
            members.update(range(int(first), int(last or first) + 1))
        if cpu not in members:
            raise ValueError(f"invalid Linux thread sibling list for CPU {cpu}: {siblings}")
        topology[cpu] = frozenset(members)
    available = topology.keys()
    for cpu, siblings in topology.items():
        if any(topology[sibling] != siblings for sibling in available & siblings):
            raise ValueError(f"inconsistent Linux thread sibling topology for CPU {cpu}")
    return {cpu: (min(siblings), 0) for cpu, siblings in topology.items()}


def _available_physical_cpus() -> dict[int, tuple[int, int]]:
    try:
        if sys.platform == "win32":
            cpus = _windows_physical_cpus()
        elif sys.platform == "linux":
            cpus = _linux_physical_cpus()
        else:
            raise ValueError(f"platform {sys.platform!r} is unsupported")
        if not cpus:
            raise ValueError("no usable processor IDs reported")
        return cpus
    except (AttributeError, OSError, psutil.Error, ValueError) as exc:
        raise ValueError(f"Disjoint CPU affinity unavailable: {exc}") from exc


def disjoint_affinity_masks(workers: int, cores: int) -> tuple[tuple[int, ...], ...]:
    """Allocate one available logical CPU per physical core, fastest classes first."""
    if type(workers) is not int or type(cores) is not int or workers < 1 or cores < 1:
        raise ValueError("workers and cores must both be positive integers")
    topology = _available_physical_cpus()
    ordered = sorted(topology, key=lambda cpu: (-topology[cpu][1], cpu))
    representatives: dict[int, int] = {}
    for cpu in ordered:
        physical_core, _ = topology[cpu]
        representatives.setdefault(physical_core, cpu)
    available = list(representatives.values())
    required = workers * cores
    if required > len(available):
        raise ValueError(
            f"Disjoint CPU affinity requires {required} physical cores "
            f"({workers} workers × {cores} cores), but only {len(available)} are available."
        )
    return tuple(tuple(available[start : start + cores]) for start in range(0, required, cores))


def validate_disjoint_affinity_masks(masks: tuple[tuple[int, ...], ...], cores: int) -> None:
    """Reject stale or overlapping preflight masks, including distinct SMT sibling IDs."""
    topology = _available_physical_cpus()
    assigned_cores: set[int] = set()
    for mask in masks:
        if len(mask) != cores:
            raise ValueError(f"Each disjoint CPU affinity mask must contain {cores} processor IDs.")
        for cpu in mask:
            if type(cpu) is not int or cpu not in topology:
                raise ValueError(f"Disjoint CPU affinity processor ID {cpu!r} is unavailable.")
            physical_core, _ = topology[cpu]
            if physical_core in assigned_cores:
                raise ValueError(
                    f"Disjoint CPU affinity masks overlap on a physical core (CPU {cpu})."
                )
            assigned_cores.add(physical_core)


def detect_hardware() -> HardwareInfo:
    """Detect local host physical/logical CPU cores, hybrid P/E topology, and RAM."""
    physical = psutil.cpu_count(logical=False)
    logical = psutil.cpu_count(logical=True)

    fallback_cores = os.cpu_count() or 1
    if physical is None or physical < 1:
        physical = fallback_cores
    if logical is None or logical < physical:
        logical = max(physical, fallback_cores)

    vm = psutil.virtual_memory()
    total_ram_gb = max(0.0, vm.total / _BYTES_PER_GB)
    available_ram_gb = max(0.0, vm.available / _BYTES_PER_GB)

    p_cores, e_cores = _detect_hybrid_core_counts_windows()
    if p_cores is not None and e_cores is not None and (p_cores + e_cores) != physical:
        # Some VMs or masked topologies report mismatched totals; trust physical count.
        logger.debug(
            "CPU set core sum (%d P + %d E) differs from psutil physical count (%d)",
            p_cores,
            e_cores,
            physical,
        )

    return HardwareInfo(
        physical_cores=int(physical),
        logical_cores=int(logical),
        available_ram_gb=available_ram_gb,
        total_ram_gb=total_ram_gb,
        p_cores=p_cores,
        e_cores=e_cores,
    )


def assess_budget(
    info: HardwareInfo,
    workers: int,
    cores: int,
    ram_per_worker_gb: float = 3.0,
) -> tuple[str, str]:
    """Assess CPU and RAM budget for a parallel HEC-RAS batch configuration.

    Returns ``(level, message)`` where ``level`` is ``"green"``, ``"amber"``,
    or ``"red"`` and ``message`` is a concise human-readable explanation.
    """
    if workers < 1:
        raise ValueError("workers must be >= 1")
    if cores < 1:
        raise ValueError("cores must be >= 1")
    if ram_per_worker_gb < 0:
        raise ValueError("ram_per_worker_gb must be >= 0")

    total_solver_cores = workers * cores
    estimated_ram_gb = workers * ram_per_worker_gb
    usable_physical = info.usable_physical_cores

    # CPU budget assessment
    reasons: list[str] = []
    if total_solver_cores > info.logical_cores:
        cpu_level = "red"
        reasons.append(
            f"CPU oversubscribed ({total_solver_cores} solver cores > "
            f"{info.logical_cores} logical processors)"
        )
    elif total_solver_cores > usable_physical:
        cpu_level = "amber"
        reasons.append(
            f"Exceeds {usable_physical} physical cores "
            f"(using hyper-threading up to {info.logical_cores} logical)"
        )
    else:
        cpu_level = "green"

    # RAM budget assessment
    if estimated_ram_gb == 0.0:
        ram_level = "green"
        ram_pct = 0.0
    elif info.available_ram_gb <= 0.0:
        ram_level = "red"
        ram_pct = 100.0
        reasons.append("No available RAM detected")
    else:
        ram_ratio = estimated_ram_gb / info.available_ram_gb
        ram_pct = ram_ratio * 100.0
        if ram_ratio > 0.95:
            ram_level = "red"
            reasons.append(
                f"RAM oversubscribed (est. {estimated_ram_gb:.1f} GB > 95% of "
                f"{info.available_ram_gb:.1f} GB available)"
            )
        elif ram_ratio > 0.80:
            ram_level = "amber"
            reasons.append(
                f"RAM tight (est. {estimated_ram_gb:.1f} GB is {ram_pct:.0f}% of "
                f"{info.available_ram_gb:.1f} GB available)"
            )
        else:
            ram_level = "green"

    level = (
        cpu_level
        if _SEVERITY_ORDER[cpu_level] >= _SEVERITY_ORDER[ram_level]
        else ram_level
    )

    summary = (
        f"{workers}x{cores} = {total_solver_cores} solver cores "
        f"({usable_physical} physical / {info.logical_cores} logical); "
        f"est. {estimated_ram_gb:.1f} / {info.available_ram_gb:.1f} GB available RAM"
    )

    if level == "green":
        notes: list[str] = []
        if total_solver_cores == usable_physical and usable_physical > 1:
            notes.append(
                f"leaving 0 physical cores spare (recommended cap: {info.recommended_core_cap})"
            )
        if info.is_hybrid_cpu:
            notes.append(f"hybrid CPU ({info.p_cores}P + {info.e_cores}E)")
        suffix = f" ({'; '.join(notes)})" if notes else ""
        return "green", f"Within hardware budget: {summary}{suffix}."

    detail = "; ".join(reasons)
    prefix = "High resource risk" if level == "red" else "Resource warning"
    return level, f"{prefix}: {detail}. ({summary})"
