"""Bounded GitHub HTTPS transfers. No shell, connectivity probes or persistent jobs."""

from __future__ import annotations

import logging
import socket
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from http.client import IncompleteRead
from typing import BinaryIO
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ras_parallel_runner import __version__

logger = logging.getLogger(__name__)
_AGENT = f"RAS-Parallel-Runner/{__version__}"
_CHUNK = 256 * 1024
_HOSTS = {
    "api.github.com",
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
}
_REDIRECTS = {301, 302, 303, 307, 308}


class UpdateError(Exception):
    """An update problem safe to display without exposing signed download URLs."""


class _ManualRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_error(code: int) -> UpdateError:
    if code == 407:
        return UpdateError("Your network proxy requires sign-in (HTTP 407).")
    return UpdateError(f"GitHub returned HTTP {code}.")


def _winhttp_error(host: str, code: int) -> Exception:
    # WinHTTP reports its own error codes, not the socket errors urllib raises.
    # Only timeout, DNS, connect, dropped connection and resend are retryable.
    if code in {12002, 12007, 12029, 12030, 12032}:
        return ConnectionError(code, "WinHTTP connection interrupted")
    if code in {12037, 12038, 12045, 12057, 12157, 12169, 12170, 12175}:
        return UpdateError(
            f"Windows could not verify the secure connection to {host} (WinHTTP {code})."
        )
    if code in {12166, 12167, 12178, 12180}:
        return UpdateError(f"Windows could not configure the network proxy (WinHTTP {code}).")
    return UpdateError(f"Windows could not connect to {host} (WinHTTP {code}).")


def _python_get(url: str, timeout: int, write: Callable[[bytes], None]) -> str | None:
    # A broken optional Python TLS stack must not prevent the GUI or WinHTTP from starting.
    try:
        import ssl
    except ImportError as exc:
        raise UpdateError("The Python HTTPS fallback is unavailable in this build.") from exc

    request = Request(url, headers={"User-Agent": _AGENT, "Accept-Encoding": "identity"})
    try:
        response = build_opener(_ManualRedirects).open(request, timeout=timeout)
    except HTTPError as exc:
        with exc:
            if exc.code in _REDIRECTS:
                return exc.headers.get("Location", "")
            raise _http_error(exc.code) from exc
    except URLError as exc:
        reason = exc.reason
        if isinstance(reason, (ConnectionError, TimeoutError, socket.gaierror)):
            raise reason from exc
        if isinstance(reason, ssl.SSLCertVerificationError):
            code = getattr(reason, "verify_code", None)
            detail = f" (certificate error {code})" if code else ""
            raise UpdateError(
                f"Could not verify the certificate for {request.host}{detail}."
            ) from exc
        if isinstance(reason, ssl.SSLError):
            raise UpdateError(f"The TLS connection to {request.host} failed.") from exc
        if str(reason).startswith("Tunnel connection failed: 407"):
            raise _http_error(407) from exc
        if isinstance(reason, PermissionError):
            raise UpdateError(f"Network access to {request.host} was denied.") from exc
        raise UpdateError(f"Could not connect to {request.host}.") from exc
    with response:
        if response.status != 200:
            raise _http_error(response.status)
        # read1 returns available bytes promptly, so a slow link still gets
        # regular deadline and cancellation checks.
        while chunk := response.read1(_CHUNK):
            write(chunk)
    return None


def _windows_get(url: str, timeout: int, write: Callable[[bytes], None]) -> str | None:
    """Use Windows' own TLS stack and automatic system proxy configuration."""
    import ctypes as c
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID, WORD

    api = c.WinDLL("winhttp.dll", use_last_error=True, winmode=0x800)  # System32
    parts = urlsplit(url)

    def call(name, result, types, *args):
        func = getattr(api, "WinHttp" + name)
        func.argtypes, func.restype = types, result
        value = func(*args)
        if not value:
            raise _winhttp_error(parts.netloc, c.get_last_error())
        return value

    resource = parts.path + ("?" + parts.query if parts.query else "")
    with ExitStack() as stack:
        def handle(name, types, *args):
            value = call(name, HANDLE, types, *args)
            stack.callback(call, "CloseHandle", BOOL, [HANDLE], value)
            return value

        session = handle(
            "Open", [LPCWSTR, DWORD, LPCWSTR, LPCWSTR, DWORD], _AGENT, 4, None, None, 0
        )
        call("SetTimeouts", BOOL, [HANDLE, *([c.c_int] * 4)], session, *([timeout * 1000] * 4))
        server = handle("Connect", [HANDLE, LPCWSTR, WORD, DWORD], session, parts.hostname, 443, 0)
        req = handle(
            "OpenRequest", [HANDLE, LPCWSTR, LPCWSTR, LPCWSTR, LPCWSTR, LPVOID, DWORD],
            server, "GET", resource, None, None, None, 0x00800000,  # WINHTTP_FLAG_SECURE
        )
        # WINHTTP_OPTION_DISABLE_FEATURE: no cookies or automatic redirects.
        flags = DWORD(3)
        call("SetOption", BOOL, [HANDLE, DWORD, LPVOID, DWORD], req, 63, c.byref(flags), 4)
        call(
            "SendRequest", BOOL, [HANDLE, LPCWSTR, DWORD, LPVOID, DWORD, DWORD, c.c_size_t],
            req, None, 0, None, 0, 0, 0,
        )
        call("ReceiveResponse", BOOL, [HANDLE, LPVOID], req, None)

        def header(field):
            buf = c.create_unicode_buffer(8192)
            length = DWORD(c.sizeof(buf))
            call(
                "QueryHeaders", BOOL, [HANDLE, DWORD, LPCWSTR, LPVOID, LPVOID, LPVOID],
                req, field, None, buf, c.byref(length), None,
            )
            return buf.value

        status = int(header(19))  # WINHTTP_QUERY_STATUS_CODE
        if status in _REDIRECTS:
            return header(33)  # WINHTTP_QUERY_LOCATION
        if status != 200:
            raise _http_error(status)
        buf, count = c.create_string_buffer(_CHUNK), DWORD()
        while True:
            call(
                "ReadData", BOOL, [HANDLE, LPVOID, DWORD, LPVOID], req, buf, _CHUNK, c.byref(count)
            )
            if not count.value:
                break
            write(buf[:count.value])
    return None


def download(
    url: str,
    output: BinaryIO,
    limit: int,
    progress: Callable[[int], None],
    *,
    metadata: bool = False,
) -> None:
    """Retry transport failures once, never HTTP denials, TLS or validation failures."""
    deadline = time.monotonic() + (16 if metadata else 600)

    def write(chunk: bytes) -> None:
        if output.tell() + len(chunk) > limit:
            raise UpdateError("GitHub sent more data than expected.")
        if time.monotonic() > deadline:
            raise UpdateError("The connection to GitHub timed out.")
        output.write(chunk)
        progress(output.tell())

    # Start with Windows' certificate chain engine and automatic proxy settings.
    # OpenSSL can reject a chain the managed Windows desktop already trusts.
    clients = [_windows_get, _python_get] if sys.platform == "win32" else [_python_get]
    for get in clients:
        output.seek(0)
        output.truncate()
        progress(0)
        current = url
        try:
            for _ in range(5):
                parts = urlsplit(current)
                if parts.scheme != "https" or parts.netloc not in _HOSTS or "\\" in current:
                    raise UpdateError("Unexpected GitHub download address.")
                redirect = get(current, 6 if metadata else 15, write)
                if redirect is None:
                    if not metadata and output.tell() != limit:
                        raise IncompleteRead(b"")
                    return
                if not redirect or metadata:
                    raise UpdateError("Unexpected redirect from GitHub.")
                current = urljoin(current, redirect)
            raise UpdateError("Too many redirects from GitHub.")
        except (ConnectionError, TimeoutError, socket.gaierror, IncompleteRead) as exc:
            if get is clients[-1] or time.monotonic() >= deadline:
                raise UpdateError("The connection to GitHub was interrupted.") from exc
            logger.info(
                "WinHTTP transfer from %s interrupted (%s); retrying with Python HTTPS",
                parts.netloc, getattr(exc, "errno", None) or type(exc).__name__,
            )
