"""Regression tests for the source project comparison used by solver tests."""

import hashlib
from pathlib import Path

import pytest

from ..source_integrity import assert_source_unchanged, snapshot_tree
from .fs_helpers import create_directory_link


def test_reports_same_size_edit_rename_removal_and_unexpected_output(tmp_path: Path) -> None:
    terrain = tmp_path / "Terrain"
    terrain.mkdir()
    tile = terrain / "tile.tif"
    tile.write_bytes(b"old")
    plan = tmp_path / "Model.p01"
    plan.write_bytes(b"plan")
    flow = tmp_path / "Model.u01"
    flow.touch()

    before = snapshot_tree(tmp_path)
    assert before["Terrain/tile.tif"] == hashlib.sha256(b"old").hexdigest()
    assert_source_unchanged(tmp_path, before)
    tile.write_bytes(b"new")
    plan.rename(tmp_path / "Model.p02")
    flow.unlink()
    (tmp_path / "Model.p01.hdf").write_bytes(b"output")
    (tmp_path / "scratch").mkdir()

    with pytest.raises(AssertionError) as error:
        assert_source_unchanged(tmp_path, before)
    report = str(error.value)
    assert "Added (3): Model.p01.hdf, Model.p02, scratch/" in report
    assert "Removed (2): Model.p01, Model.u01" in report
    assert "Modified (1): Terrain/tile.tif" in report


def test_snapshot_refuses_directory_links(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    create_directory_link(other, source / "redirect")
    with pytest.raises(AssertionError, match="Unexpected link.*redirect"):
        snapshot_tree(source)
