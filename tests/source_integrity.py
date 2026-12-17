"""Read-only comparisons of HEC-RAS project trees, independent of output checksums."""

import hashlib
from pathlib import Path

from ras_parallel_runner.engine._workspace_fs import is_link_or_junction


def snapshot_tree(root: Path) -> dict[str, str]:
    """Index relative paths, including empty directories, without following links."""
    snapshot = {}

    def visit(directory: Path) -> None:
        for entry in directory.iterdir():
            name = entry.relative_to(root).as_posix()
            if is_link_or_junction(entry):
                raise AssertionError(f"Unexpected link in source project: {name}")
            if entry.is_dir():
                snapshot[name + "/"] = ""
                visit(entry)
            elif entry.is_file():
                # Stream large terrain and HDF files without loading them into memory.
                with entry.open("rb") as handle:
                    snapshot[name] = hashlib.file_digest(handle, "sha256").hexdigest()
            else:
                raise AssertionError(f"Unexpected source entry: {name}")

    if is_link_or_junction(root) or not root.is_dir():
        raise AssertionError(f"Expected a real source directory: {root}")
    visit(root)
    return snapshot


def assert_source_unchanged(root: Path, before: dict[str, str]) -> None:
    """Report paths instead of dumping thousands of hashes on a mismatch."""
    after = snapshot_tree(root)
    if before == after:
        return
    changes = {
        "Added": after.keys() - before.keys(),
        "Removed": before.keys() - after.keys(),
        "Modified": {p for p in before.keys() & after.keys() if before[p] != after[p]},
    }
    details = [
        f"{kind} ({len(paths)}): {', '.join(sorted(paths)[:20])}"
        for kind, paths in changes.items()
        if paths
    ]
    raise AssertionError(f"Source project changed under {root}\n" + "\n".join(details))
