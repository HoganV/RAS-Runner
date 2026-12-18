"""Discover stable releases and stage a verified runtime for the Windows launcher."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from threading import Event

from packaging.version import Version

from ras_parallel_runner import __version__, runtime_cache
from ras_parallel_runner.engine._workspace_fs import _replace_temp_file
from ras_parallel_runner.update_download import UpdateError, download

logger = logging.getLogger(__name__)
RELEASES = "https://github.com/HoganV/RAS-Runner/releases"
_LATEST = "https://api.github.com/repos/HoganV/RAS-Runner/releases/latest"
PACKAGE = "RasParallelRunner-update-win-x64.zip"
_MAX_SIZE = 512 * 1024 * 1024
_STABLE = r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}"
_SHA = r"[0-9a-f]{64}"


@dataclass(frozen=True)
class Release:
    version: str
    size: int = 0
    sha256: str = ""

    @property
    def url(self) -> str:
        return f"{RELEASES}/download/v{self.version}/{PACKAGE}"


class Cancelled(Exception):
    """The user cancelled before publication."""


def managed_launch() -> bool:
    return bool(getattr(sys, "frozen", False) and os.environ.get("RPR_LAUNCHER_VERSION"))


def check_for_update() -> Release | None:
    """Only offer releases newer than this build; never take a URL from the response."""
    data = io.BytesIO()
    download(_LATEST, data, 1024 * 1024, lambda _: None, metadata=True)
    try:
        item = json.loads(data.getvalue())
        tag = item["tag_name"]
        if not re.fullmatch("v" + _STABLE, tag) or item["draft"] or item["prerelease"]:
            return None
        if Version(tag[1:]) <= Version(__version__):
            return None
        release = Release(tag[1:])
        assets = [asset for asset in item["assets"] if asset["name"] == PACKAGE]
        if len(assets) == 1:
            asset = assets[0]
            digest = asset.get("digest")
            size = asset.get("size")
            if (
                asset.get("browser_download_url") == release.url
                and asset.get("state") == "uploaded"
                and type(size) is int
                and 0 < size <= _MAX_SIZE
                and isinstance(digest, str)
                and re.fullmatch(f"sha256:{_SHA}", digest)
            ):
                return Release(release.version, size, digest[7:])
        # An incompatible future launcher or missing digest needs a manual update.
        return release
    except (KeyError, TypeError, ValueError, RecursionError) as exc:
        raise UpdateError("GitHub did not return valid release information.") from exc


def _verify(path: Path, release: Release, cancel: Event) -> None:
    if path.stat().st_size != release.size:
        raise UpdateError("The ZIP size does not match this release.")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != release.sha256:
            raise UpdateError("The ZIP failed the GitHub SHA-256 check. Try a fresh download.")
    # Verify the complete inventory before replacing even the update *selection*.
    # The launcher repeats verification on disk before executing anything.
    try:
        with zipfile.ZipFile(path) as archive:
            files = archive.infolist()
            unpacked = sum(item.file_size for item in files)
            if (
                len(files) > 20_000
                or unpacked > 1024**3
                or archive.getinfo("ready.json").file_size > 4 * 1024 * 1024
                or len({item.filename.casefold() for item in files}) != len(files)
            ):
                raise ValueError
            manifest = json.loads(archive.read("ready.json"))
            hashes = manifest["files"]
            if (
                manifest["schema"] != 1
                or manifest["version"] != release.version
                or not isinstance(hashes, dict)
                or "RasParallelRunner.exe" not in hashes
                or len(hashes) + 1 != len(files)
            ):
                raise ValueError
            if shutil.disk_usage(path.parent).free < unpacked:
                raise UpdateError("Free some space in Local AppData and try again.")
            for item in files:
                if cancel.is_set():
                    raise Cancelled
                name = item.filename
                if name == "ready.json":
                    continue
                if (
                    PureWindowsPath(name).anchor
                    or ":" in name
                    or "\\" in name
                    or any(not part or part.endswith((" ", ".")) for part in name.split("/"))
                    or stat.S_ISLNK(item.external_attr >> 16)
                ):
                    raise ValueError
                with archive.open(item) as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != hashes[name]:
                        raise ValueError
    except (KeyError, TypeError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        raise UpdateError("The ZIP is not a valid runtime for this release.") from exc


def _previous(receipt: Path) -> tuple[str, str] | None:
    import pywintypes
    import win32crypt

    try:
        if runtime_cache._is_link(receipt):
            raise UpdateError("Unexpected link in the runtime cache.")
        if receipt.stat().st_size <= 16384:
            _, data = win32crypt.CryptUnprotectData(receipt.read_bytes(), None, None, None, 1)
            match = re.fullmatch(rf"RPR1 ({_STABLE}) ({_SHA})", data.decode("ascii"))
            if match:
                return match[1], match[2]
    except FileNotFoundError:
        pass
    except (pywintypes.error, UnicodeError):
        logger.info("Replacing unreadable update receipt")
    return None


def _publish(root: Path, archive: Path, release: Release) -> None:
    import win32crypt

    # Match ProtectedData.CurrentUser in Launcher.cs. The receipt pins a digest,
    # never an arbitrary executable path. Publish it last, under the launcher's lock.
    data = f"RPR1 {release.version} {release.sha256}".encode("ascii")
    sealed = win32crypt.CryptProtectData(data, "RAS Parallel Runner", None, None, None, 1)
    pending = archive.with_suffix(".receipt")
    pending.write_bytes(sealed)
    receipt = root / ".update"
    with runtime_cache.prepare_lock(root):
        previous = _previous(receipt)
        if previous and Version(previous[0]) > Version(release.version):
            raise UpdateError("Another window already installed a newer version. Restart the app.")
        target = root / f"update-{release.sha256}.zip"
        _replace_temp_file(archive, target, default_retries=3)
        try:
            _replace_temp_file(pending, receipt, default_retries=3)
        except OSError:
            if not previous or previous[1] != release.sha256:
                target.unlink(missing_ok=True)
            raise
        if previous and previous[1] != release.sha256:
            try:
                (root / f"update-{previous[1]}.zip").unlink(missing_ok=True)
            except OSError:
                logger.info("Leaving a busy update archive in the runtime cache")


def stage_update(
    release: Release,
    progress: Callable[[int], None],
    cancel: Event,
    local_zip: Path | None = None,
) -> None:
    """Download or import an approved copy of the same asset; never touch the running EXE."""
    current = runtime_cache.current_runtime()
    if not current or not managed_launch():
        raise UpdateError("Open the downloaded launcher to install updates.")
    if (
        not re.fullmatch(_STABLE, release.version)
        or Version(release.version) <= Version(__version__)
        or not re.fullmatch(_SHA, release.sha256)
        or not 0 < release.size <= _MAX_SIZE
    ):
        raise UpdateError("No verified package is available for this release.")

    last = 0

    def report(count: int) -> None:
        nonlocal last
        if cancel.is_set():
            raise Cancelled
        if count == 0 or count == release.size or count - last >= 256 * 1024:
            progress(count)
            last = count

    root = current.parent
    with tempfile.TemporaryDirectory(dir=root, prefix=".download-") as temp:
        archive = Path(temp) / PACKAGE
        with archive.open("xb") as output:
            if local_zip is None:
                download(release.url, output, release.size, report)
            else:
                with local_zip.open("rb") as source:
                    while chunk := source.read(256 * 1024):
                        if output.tell() + len(chunk) > release.size:
                            raise UpdateError("Select the update ZIP for this version.")
                        output.write(chunk)
                        report(output.tell())
        _verify(archive, release, cancel)
        if cancel.is_set():
            raise Cancelled
        _publish(root, archive, release)
