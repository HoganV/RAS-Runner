"""Find Runner recovery artifacts and copy them out without modifying a run."""

from __future__ import annotations

import os
import re
import shutil
import stat
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ras_parallel_runner.engine._copyback import check_output_path, check_unlinked
from ras_parallel_runner.engine._workspace_fs import file_digest, is_link_or_junction, paths_overlap
from ras_parallel_runner.engine.manifest import MANIFEST_FILENAME, unfinished_manifest

_STAMP = r"\d{8}_\d{6}_[a-f0-9]{6}"
_RUN = re.compile(rf".+_run_{_STAMP}")
_SLOT = re.compile(r"worker_\d{2,}_p(\d{2})_\d{3,}")
_GROUPS = (
    (
        "_failed_workers",
        "Retained worker",
        re.compile(r"p(\d{2})_worker_\d{2,}_\d{8}_\d{6}_\d{3,}"),
    ),
    ("_pending_copyback", "Pending copy-back", re.compile(rf"p(\d{{2}})_{_STAMP}")),
)


@dataclass(frozen=True)
class RecoveryItem:
    kind: str
    path: Path
    size_bytes: int
    plans: tuple[str, ...] = ()
    project: Path | None = None
    skipped_links: int = 0

    @property
    def folder(self) -> Path:
        return self.path.parent if self.project is not None else self.path


@dataclass
class RecoveryScan:
    items: list[RecoveryItem] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)


def _entries(root: Path) -> Iterator[tuple[Path, int | None]]:
    """Yield regular files and count links separately, including terrain junctions."""
    pending = [root]
    while pending:
        directory = pending.pop()
        check_unlinked(directory)
        for path in directory.iterdir():
            info = path.lstat()
            if is_link_or_junction(path):
                yield path, None
            elif stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                yield path, info.st_size
            else:
                raise OSError(f"Unsupported recovery entry: {path}")


def discover_recovery(locations: Iterable[Path]) -> RecoveryScan:
    """Scan scratch roots, individual runs and explicit output folders or manifests.

    Only descend into recognized scratch artifacts. A manifest's project and output
    paths are display data, never additional locations to traverse.
    """
    result = RecoveryScan()
    seen: set[Path] = set()

    def inspect_manifest(path: Path) -> None:
        if path in seen:
            return
        seen.add(path)
        try:
            check_unlinked(path)
            if not path.is_file():
                return
            project, plans = unfinished_manifest(path)
            if plans:
                result.items.append(
                    RecoveryItem("Unfinished run", path, path.stat().st_size, tuple(plans), project)
                )
        except (OSError, ValueError, RecursionError) as exc:
            result.issues.append(f"{path}: {exc}")

    def inspect_folder(path: Path, kind: str, plan: str | None = None) -> None:
        if path in seen:
            return
        seen.add(path)
        try:
            check_unlinked(path)
            if not path.is_dir():
                return
            size = links = 0
            for _, length in _entries(path):
                if length is None:
                    links += 1
                else:
                    size += length
            result.items.append(
                RecoveryItem(kind, path, size, (plan,) if plan else (), skipped_links=links)
            )
        except OSError as exc:
            result.issues.append(f"{path}: {exc}")

    def children(path: Path) -> list[Path]:
        try:
            check_unlinked(path)
            return sorted(path.iterdir(), reverse=True) if path.is_dir() else []
        except OSError as exc:
            result.issues.append(f"{path}: {exc}")
            return []

    def inspect_run(run: Path) -> None:
        if run in seen:
            return
        seen.add(run)
        inspect_manifest(run / MANIFEST_FILENAME)
        for name, kind, pattern in _GROUPS:
            for item in children(run / name):
                if match := pattern.fullmatch(item.name):
                    inspect_folder(item, kind, match[1])
        for item in children(run):
            if match := _SLOT.fullmatch(item.name):
                inspect_folder(item, "Worker slot", match[1])
            elif item.name == "_model_seed":
                inspect_folder(item, "Model seed")

    for location in dict.fromkeys(locations):
        if location.name == MANIFEST_FILENAME:
            inspect_manifest(location)
        elif _RUN.fullmatch(location.name):
            inspect_run(location)
        else:
            inspect_manifest(location / MANIFEST_FILENAME)
            for run in children(location):
                if _RUN.fullmatch(run.name):
                    inspect_run(run)
    return result


def copy_recovery(item: RecoveryItem, parent: Path) -> tuple[Path, int]:
    """Create a new checked copy. Never merge it into existing files or follow links."""
    if item.project is not None:
        raise ValueError("Select a retained folder to copy.")
    source = item.path
    check_unlinked(source)
    check_unlinked(parent)
    if not source.is_dir() or not parent.is_dir():
        raise OSError("The recovery folder or destination is unavailable.")
    run = source.parent.parent if source.parent.name.startswith("_") else source.parent
    if not _RUN.fullmatch(run.name):
        raise ValueError("Unrecognized scratch run.")
    target = parent / f"Recovered-{source.name}-{uuid.uuid4().hex[:8]}"
    if paths_overlap(run, target):
        raise ValueError("Choose a destination outside the scratch run.")
    staging = target.with_suffix(".partial")
    staging.mkdir()
    skipped = 0
    try:
        for path, size in _entries(source):
            if size is None:
                skipped += 1
                continue
            relative = path.relative_to(source)
            dest = check_output_path(staging, relative)
            dest.parent.mkdir(parents=True, exist_ok=True)
            check_unlinked(path)
            check_unlinked(dest)
            with path.open("rb") as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            if dest.stat().st_size != size or file_digest(path) != file_digest(dest):
                raise OSError(f"Recovery copy could not be verified: {relative}")
        if os.path.lexists(target):
            raise FileExistsError(target)
        staging.rename(target)
    except OSError as exc:
        raise OSError(f"Copy incomplete in {staging}. {exc}") from exc
    return target, skipped
