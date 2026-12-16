"""Read-only, on-demand data for the plan QA dialog."""

from __future__ import annotations

import codecs
import os
import stat
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import h5py
import numpy as np

from ras_parallel_runner.engine.hdf_qa import (
    _extract_runtime_and_vol_from_messages,
    _read_compute_messages,
    _read_runtime,
    _Runtime,
)

_UNSTEADY_SUMMARY = "Results/Unsteady/Summary"
_MAX_RETAINED_LOG_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class QaDetails:
    messages: str
    log_path: Path | None
    volume: tuple[tuple[str, str], ...]
    diagnostics: tuple[tuple[str, str], ...]
    runtime: _Runtime
    notes: tuple[str, ...]


def _attribute_rows(handle: h5py.File, path: str) -> tuple[tuple[str, str], ...]:
    group = handle.get(path)
    if group is None:
        return ()
    if not isinstance(group, h5py.Group):
        raise TypeError(f"'{path}' is not an HDF5 group.")
    rows = []
    for name, value in group.attrs.items():
        if isinstance(value, np.ndarray) and value.size == 1:
            value = value.item()
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace").rstrip("\0")
        rows.append((str(name), str(value)))
    return tuple(rows)


def _retained_log_paths(
    root: Path, plan_number: str, project_stem: str | None
) -> list[Path]:
    suffixes = (
        f".p{plan_number}.computemsgs.txt",
        f".p{plan_number}.comp_msgs.txt",
        f".bco{plan_number}",
    )
    paths = sorted(root.iterdir(), key=lambda path: path.name.casefold())
    matches = [
        (path, path.name.casefold().removesuffix(suffix))
        for suffix in suffixes
        for path in paths
        if path.name.casefold().endswith(suffix)
    ]
    if project_stem is None:
        stems = {stem for _, stem in matches}
        if len(stems) > 1:
            raise ValueError("Multiple projects have a retained log for this plan number.")
        project_stem = next(iter(stems), "")
    return [path for path, stem in matches if stem == project_stem.casefold()]


def _read_retained_log(path: Path) -> tuple[str, bool]:
    """Accept only a regular file in the retained worker; avoid links and binary files."""
    if not stat.S_ISREG(path.lstat().st_mode) or path.resolve().parent != path.parent.resolve():
        raise ValueError("Not a regular file in the retained worker.")
    flags = os.O_RDONLY
    for flag in ("O_BINARY", "O_NOFOLLOW", "O_NONBLOCK"):
        flags |= getattr(os, flag, 0)
    with os.fdopen(os.open(path, flags), "rb") as log:
        if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
            raise ValueError("Not a regular text file.")
        content = log.read(_MAX_RETAINED_LOG_BYTES + 1)

    truncated = len(content) > _MAX_RETAINED_LOG_BYTES
    content = content[:_MAX_RETAINED_LOG_BYTES]
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = content.decode("utf-16", errors="replace")
    else:
        try:
            text = codecs.getincrementaldecoder("utf-8-sig")().decode(
                content, final=not truncated
            )
        except UnicodeDecodeError:
            text = content.decode("cp1252", errors="replace")
    if "\0" in text:
        raise ValueError("File contains binary data.")
    return text, truncated


def load_qa_details(
    hdf_path: Path | None,
    *,
    retained_worker_dir: Path | None,
    plan_number: str,
    project_stem: str | None,
    cancel: Event,
) -> QaDetails:
    """Read HDF metadata and the full embedded log, or a failed worker's text log.

    The caller supplies a retained workspace only for failed runs. Missing sections
    produce notes while leaving the remaining available sections inspectable.
    """
    def check_cancelled() -> None:
        if cancel.is_set():
            raise CancelledError

    check_cancelled()
    messages = ""
    log_path = None
    volume: tuple[tuple[str, str], ...] = ()
    diagnostics: tuple[tuple[str, str], ...] = ()
    runtime = _Runtime()
    msg_volume_pct = None
    notes: list[str] = []
    if hdf_path is not None:
        try:
            if not hdf_path.is_file():
                raise OSError("Path is missing or is not a regular file.")
            with h5py.File(hdf_path, "r") as handle:
                try:
                    messages = _read_compute_messages(handle, check_cancelled)
                    if messages.strip():
                        log_path = hdf_path
                    else:
                        notes.append("The HDF has no embedded compute messages.")
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    notes.append(f"Could not read embedded compute messages: {exc}")
                check_cancelled()
                try:
                    volume = _attribute_rows(handle, f"{_UNSTEADY_SUMMARY}/Volume Accounting")
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    notes.append(f"Could not read HDF volume accounting: {exc}")
                try:
                    diagnostics = _attribute_rows(handle, _UNSTEADY_SUMMARY)
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    notes.append(f"Could not read the HDF unsteady summary: {exc}")
            check_cancelled()
            runtime, msg_volume_pct = _read_runtime(hdf_path, messages)
        except OSError as exc:
            notes.append(f"Could not read HDF '{hdf_path.name}': {exc}")

    if log_path is None and retained_worker_dir is not None:
        try:
            for path in _retained_log_paths(retained_worker_dir, plan_number, project_stem):
                check_cancelled()
                try:
                    text, truncated = _read_retained_log(path)
                except (OSError, ValueError) as exc:
                    notes.append(f"Could not read retained log '{path.name}': {exc}")
                    continue
                if text.strip():
                    messages, log_path = text, path
                    if truncated:
                        notes.append("Showing the first 8 MiB of the retained text log.")
                    break
            else:
                notes.append("No readable retained compute log for this plan.")
        except (OSError, ValueError) as exc:
            notes.append(f"Could not select a retained compute log: {exc}")
        if log_path is not None:
            text_runtime, text_volume_pct = _extract_runtime_and_vol_from_messages(messages)
            merged = (
                hdf_value if hdf_value is not None else text_value
                for hdf_value, text_value in zip(runtime, text_runtime, strict=True)
            )
            runtime = _Runtime(*merged)
            if msg_volume_pct is None:
                msg_volume_pct = text_volume_pct

    if not volume and msg_volume_pct is not None:
        volume = (("Overall volume error (compute log)", f"{msg_volume_pct:.6g}%"),)

    check_cancelled()
    return QaDetails(messages, log_path, volume, diagnostics, runtime, tuple(notes))
