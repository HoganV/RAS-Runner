"""Exercise the native directory-link primitive on each test host."""

import os
from pathlib import Path

from ras_parallel_runner.engine._workspace_fs import create_junction, is_junction


def create_directory_link(target: Path, link: Path) -> None:
    if os.name == "nt":
        create_junction(target, link)
        assert is_junction(link)
    else:
        link.symlink_to(target, target_is_directory=True)
        assert link.is_symlink()
