"""Exercise the release contract and cache transactions without a network connection."""

import hashlib
import io
import json
import ssl
import sys
import zipfile
from dataclasses import replace
from http.client import HTTPResponse
from threading import Event
from unittest.mock import Mock

import pytest

from ras_parallel_runner import update_download as transport
from ras_parallel_runner import updates
from ras_parallel_runner.update_download import UpdateError


def _github(monkeypatch, *, tag="v0.1.10", **fields):
    release = updates.Release(tag[1:], 4096, "a" * 64)
    # Model the release as a v0.1.5 client sees it. Do not derive the public
    # asset name or URL from the implementation being tested.
    package = "RasParallelRunner-update-win-x64.zip"
    asset = {
        "name": package,
        "state": "uploaded",
        "browser_download_url": f"https://github.com/HoganV/RAS-Runner/releases/download/{tag}/{package}",
        "size": release.size,
        "digest": f"sha256:{release.sha256}",
    }
    data = {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "assets": [{"name": "RasParallelRunner.exe"}, asset],
        **fields,
    }
    monkeypatch.setattr(
        updates, "download", lambda url, out, *a, **kw: out.write(json.dumps(data).encode())
    )
    monkeypatch.setattr(updates, "__version__", "0.1.9")
    return asset, release


def test_numeric_order_stable_over_rc_and_exact_asset_identity(monkeypatch):
    asset, release = _github(monkeypatch)
    assert updates.check_for_update() == release
    monkeypatch.setattr(updates, "__version__", "0.1.10rc1")
    assert updates.check_for_update() == release
    for field, value in (
        ("name", "RasParallelRunner-update-v2-win-x64.zip"),
        ("digest", None),
        ("digest", "sha256:bad"),
        ("size", 2**31),
        ("browser_download_url", "https://example.org/update.zip"),
        ("state", "starter"),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(asset, field, value)
            assert updates.check_for_update() == updates.Release("0.1.10")


def test_updated_app_can_update_again_under_the_original_launcher(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("RPR_LAUNCHER_VERSION", "0.1.5")
    _, release = _github(monkeypatch, tag="v1.0.0")
    assert updates.managed_launch()
    assert updates.check_for_update() == release  # v0.1.9 running under v0.1.5
    monkeypatch.setattr(updates, "__version__", "1.0.0")
    assert updates.check_for_update() is None  # compare with the app, not the EXE


@pytest.mark.parametrize("fields", [
    {"tag": "v0.1.9"}, {"tag": "v0.1.8"}, {"tag": "v0.2.0rc1"}, {"tag": "v1.0.0/../../"},
    {"draft": True}, {"prerelease": True},
])
def test_skip_older_same_or_unpublished(monkeypatch, fields):
    _github(monkeypatch, **fields)
    assert updates.check_for_update() is None


def test_windows_release_check_uses_native_trust_first(monkeypatch):
    release = {"tag_name": "v0.1.3", "draft": False, "prerelease": False}
    native = Mock(side_effect=lambda url, t, write: write(json.dumps(release).encode()))
    python = Mock(side_effect=ssl.SSLCertVerificationError("untrusted"))
    monkeypatch.setattr(transport.sys, "platform", "win32")
    monkeypatch.setattr(transport, "_windows_get", native)
    monkeypatch.setattr(transport, "_python_get", python)
    assert updates.check_for_update() is None
    assert native.call_args.args[0] == "https://api.github.com/repos/HoganV/RAS-Runner/releases/latest"
    python.assert_not_called()


def test_interrupted_download_restarts_cleanly_and_checks_redirect(monkeypatch):
    url = "https://github.com/HoganV/RAS-Runner/releases/download/v1.0.0/test.zip"
    cdn = "https://release-assets.githubusercontent.com/asset?expires=123"
    attempts = []

    def windows_get(url, timeout, write):
        write(b"partial")
        raise transport._winhttp_error("github.com", 12030)

    def python_get(current, timeout, write):
        attempts.append(current)
        if current == url:
            return cdn
        write(b"complete")

    monkeypatch.setattr(transport.sys, "platform", "win32")
    monkeypatch.setattr(transport, "_python_get", python_get)
    monkeypatch.setattr(transport, "_windows_get", windows_get)
    data = io.BytesIO()
    transport.download(url, data, 8, lambda _: None)
    assert attempts == [url, cdn]
    assert data.getvalue() == b"complete"


@pytest.mark.skipif(sys.platform != "win32", reason="WinHTTP")
def test_windows_client_streams_binary_assets_and_releases_handles_without_network(monkeypatch):
    import ctypes

    api = Mock()
    api.WinHttpOpen.return_value = 1
    api.WinHttpConnect.return_value = 2
    api.WinHttpOpenRequest.return_value = 3
    chunks = iter((b"PK\x03\x04", b"\x00\xff", b""))

    def read(_request, buffer, _capacity, count):
        block = next(chunks)
        buffer[:len(block)] = block
        ctypes.cast(count, ctypes.POINTER(ctypes.c_ulong))[0] = len(block)
        return True

    def status(_request, _field, _name, buffer, *_):
        buffer.value = "200"
        return True

    api.WinHttpReadData.side_effect = read
    api.WinHttpQueryHeaders.side_effect = status
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api))
    fallback = Mock()
    monkeypatch.setattr(transport, "_python_get", fallback)
    url = "https://release-assets.githubusercontent.com/asset?sig=abc%2Fdef"
    output = io.BytesIO()
    transport.download(url, output, 6, lambda _: None)
    assert output.getvalue() == b"PK\x03\x04\x00\xff"
    fallback.assert_not_called()
    assert api.WinHttpOpenRequest.call_args.args[2] == "/asset?sig=abc%2Fdef"
    assert [call.args[0] for call in api.WinHttpCloseHandle.call_args_list] == [3, 2, 1]


@pytest.mark.parametrize("target", [
    "http://github.com/file", "https://github.com.example.org", "file:///test",
    "https://github.com@localhost/", "https://localhost:1234", "https://github.com\\@other",
])
def test_reject_untrusted_redirects_before_next_request(monkeypatch, target):
    first = Mock(return_value=target)
    second = Mock()
    monkeypatch.setattr(transport.sys, "platform", "win32")
    monkeypatch.setattr(transport, "_windows_get", first)
    monkeypatch.setattr(transport, "_python_get", second)
    with pytest.raises(UpdateError):
        transport.download("https://github.com/path", io.BytesIO(), 10, lambda _: None)
    first.assert_called_once()
    second.assert_not_called()


@pytest.mark.parametrize("error, message", [
    (transport._winhttp_error("api.github.com", 12175), "WinHTTP 12175"),
    (transport._winhttp_error("api.github.com", 12180), "proxy"),
    (transport._http_error(403), "403"),
    (transport._http_error(407), "sign-in"),
])
def test_windows_denials_and_tls_errors_are_terminal(monkeypatch, error, message):
    second = Mock()
    monkeypatch.setattr(transport.sys, "platform", "win32")
    monkeypatch.setattr(transport, "_windows_get", Mock(side_effect=error))
    monkeypatch.setattr(transport, "_python_get", second)
    with pytest.raises(UpdateError, match=message):
        updates.check_for_update()
    second.assert_not_called()


def test_python_client_distinguishes_denials_tls_and_other_errors(monkeypatch):
    monkeypatch.setattr(transport.sys, "platform", "linux")
    url = "https://api.github.com/releases"
    opener = Mock()
    opener.open.side_effect = transport.HTTPError(url, 403, "denied", {}, None)
    monkeypatch.setattr(transport, "build_opener", lambda *args: opener)
    with pytest.raises(UpdateError, match="403"):
        transport.download(url, io.BytesIO(), 8, lambda _: None, metadata=True)
    opener.open.side_effect = transport.URLError(ssl.SSLCertVerificationError("untrusted"))
    with pytest.raises(UpdateError, match="certificate"):
        transport.download(url, io.BytesIO(), 8, lambda _: None, metadata=True)
    opener.open.side_effect = transport.URLError(PermissionError("sensitive proxy info"))
    with pytest.raises(UpdateError, match=r"api.github.com was denied\.$"):
        transport.download(url, io.BytesIO(), 8, lambda _: None, metadata=True)
    monkeypatch.setattr(transport, "_python_get", lambda url, t, write: write(b"too large"))
    with pytest.raises(UpdateError, match="more data"):
        transport.download(url, io.BytesIO(), 8, lambda _: None, metadata=True)


def test_stream_github_response_into_isolated_cache(tmp_path, cache, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows DPAPI")
    path, release = _zip(tmp_path)
    data = path.read_bytes()
    socket = Mock()
    socket.makefile.return_value = io.BytesIO(
        f"HTTP/1.1 200 OK\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data
    )
    response = HTTPResponse(socket)
    response.begin()
    opener = Mock()
    opener.open.return_value = response
    monkeypatch.setattr(transport, "_windows_get", Mock(side_effect=TimeoutError))
    monkeypatch.setattr(transport, "build_opener", lambda *args: opener)
    progress = []
    updates.stage_update(release, progress.append, Event())
    assert opener.open.call_args.args[0].full_url == release.url
    assert progress[0] == 0 and progress[-1] == len(data)
    assert updates._previous(cache / ".update") == (release.version, release.sha256)


def _zip(tmp_path, version="1.2.3", extra="docs/guide.md", *, corrupt=False):
    path = tmp_path / "approved.zip"
    files = {"RasParallelRunner.exe": b"test fixture", extra: b"guide"}
    manifest = {
        "schema": 1, "version": version,
        "files": {name: hashlib.sha256(content).hexdigest() for name, content in files.items()},
    }
    if corrupt:
        files[extra] = b"wrong"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
        archive.writestr("ready.json", json.dumps(manifest))
    data = path.read_bytes()
    return path, updates.Release(version, len(data), hashlib.sha256(data).hexdigest())


@pytest.fixture
def cache(tmp_path, monkeypatch):
    root = tmp_path / "runtime"
    current = root / "current"
    current.mkdir(parents=True)
    (root / ".prepare.lock").touch()
    monkeypatch.setattr(updates, "__version__", "1.2.1")
    monkeypatch.setattr(updates, "managed_launch", lambda: True)
    monkeypatch.setattr(updates.runtime_cache, "current_runtime", lambda: current)
    return root


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_staging_pins_verified_package_and_prevents_concurrent_downgrade(
    tmp_path, cache, monkeypatch
):
    path, release = _zip(tmp_path)
    content = path.read_bytes()
    monkeypatch.setattr(updates, "download", lambda url, target, *args: target.write(content))
    updates.stage_update(release, lambda _: None, Event())
    first = cache / f"update-{release.sha256}.zip"
    assert first.read_bytes() == content
    assert updates._previous(cache / ".update") == (release.version, release.sha256)
    path, older = _zip(tmp_path, "1.2.2")
    with pytest.raises(UpdateError, match="newer"):
        updates.stage_update(older, lambda _: None, Event(), path)
    assert first.is_file()
    path, newer = _zip(tmp_path, "1.2.4")
    updates.stage_update(newer, lambda _: None, Event(), path)
    assert not first.exists()
    assert updates._previous(cache / ".update") == ("1.2.4", newer.sha256)
    assert path.is_file()
    assert not list(cache.glob(".download-*"))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_failure_publishing_receipt_preserves_last_working_update(tmp_path, cache, monkeypatch):
    path, initial = _zip(tmp_path)
    updates.stage_update(initial, lambda _: None, Event(), path)
    before = (cache / ".update").read_bytes()
    path, later = _zip(tmp_path, "1.2.4")
    replace_file = updates._replace_temp_file

    def fail_commit(source, target, **kwargs):
        if target.name == ".update":
            raise PermissionError("busy")
        replace_file(source, target, **kwargs)

    monkeypatch.setattr(updates, "_replace_temp_file", fail_commit)
    with pytest.raises(PermissionError):
        updates.stage_update(later, lambda _: None, Event(), path)
    assert (cache / ".update").read_bytes() == before
    assert list(cache.glob("*.zip")) == [cache / f"update-{initial.sha256}.zip"]


@pytest.mark.parametrize("case", [
    "tamper", "version", "inventory", "cancel", "../outside", "/abs", "C:drive", "dir\\file",
])
def test_bad_or_cancelled_transfer_keeps_previous_selection(tmp_path, cache, case):
    receipt = cache / ".update"
    receipt.write_bytes(b"previous")
    invalid_name = case if any(char in case for char in ":\\/") else "guide"
    path, release = _zip(tmp_path, extra=invalid_name, corrupt=case == "inventory")
    cancel = Event()
    if case == "tamper":
        release = replace(release, sha256="0" * 64)
    if case == "version":
        release = replace(release, version="1.2.4")
    if case == "cancel":
        cancel.set()
    with pytest.raises(updates.Cancelled if case == "cancel" else UpdateError):
        updates.stage_update(release, lambda _: None, cancel, path)
    assert receipt.read_bytes() == b"previous"
    assert not list(cache.glob("*.zip"))
    assert not list(cache.glob(".download-*"))
