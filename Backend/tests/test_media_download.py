"""Offline wire-level HTTP tests, using synthetic DNS and TLS streams."""
import asyncio
from dataclasses import replace
import hashlib
from ipaddress import ip_address
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import anyio
import httpcore

from app.services import media_download as media


HOST = "media.example.invalid"
URL = f"https://{HOST}/file;parameter?signature=private-signature%2Fvalue"
ADDRESS = "93.184.216.34"
LIMITS = media.MediaDownloadLimits(32, 32, 2, 1.0, 2.0, 5.0)
POLICY = media.MediaOriginPolicy(frozenset({HOST}))
PRIVATE = "private-signature https://private.invalid/?token=private-token"


class Wire(httpcore.AsyncNetworkStream):
    """Exercise the real HTTP/1 parser without opening a socket."""

    def __init__(self, *parts):
        self.parts = list(parts)
        self.reads = []
        self.writes = []
        self.tls = []
        self.closed = 0
        self.tls_delay = False

    async def read(self, max_bytes, timeout=None):
        self.reads.append((max_bytes, timeout))
        data = self.parts.pop(0) if self.parts else b""
        if isinstance(data, Exception):
            raise data
        if data is None:
            await asyncio.sleep(60)
            raise AssertionError("download deadline did not cancel read")
        return data

    async def write(self, buffer, timeout=None):
        self.writes.append(buffer)

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls.append((ssl_context, server_hostname, timeout))
        if self.tls_delay:
            await asyncio.sleep(60)
        return self

    async def aclose(self):
        self.closed += 1


def response(*body, headers=b"", status=b"200 OK"):
    return Wire(b"HTTP/1.1 " + status + b"\r\n" + headers + b"\r\n", *body)


class MediaDownloadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.parent = Path(self.scratch)
        self.resolve = self.enterContext(patch.object(media, "_resolve_addresses", new_callable=AsyncMock))
        self.resolve.return_value = [ip_address(ADDRESS)]
        self.dial = self.enterContext(patch.object(httpcore.AnyIOBackend, "connect_tcp", new_callable=AsyncMock))
        # If the implementation starts using a non-streaming HTTP API, fail
        # even for bodies small enough to fit in a single mock chunk.
        self.enterContext(patch.object(httpcore.AsyncConnectionPool, "request", side_effect=AssertionError("buffering")))
        self.enterContext(patch.object(httpcore.Response, "aread", side_effect=AssertionError("buffering")))

    def download(self, url=URL, *, policy=POLICY, limits=LIMITS):
        return media.download_media(url, policy=policy, limits=limits, temporary_parent=self.parent)

    async def test_cancelled_disk_write_keeps_file_open_until_write_finishes(self):
        self.dial.return_value = response(b"data", headers=b"Content-Length: 4\r\n")
        started, release = threading.Event(), threading.Event()
        original = media._write_block
        paths = []

        def blocked_write(file, *args):
            paths.append(Path(file.name))
            started.set()
            if not release.wait(5):
                raise AssertionError("fixture timeout")
            self.assertFalse(file.closed)
            original(file, *args)

        async def transfer():
            async with self.download():
                self.fail("cancelled transfer yielded media")

        with patch.object(media, "_write_block", side_effect=blocked_write):
            task = asyncio.create_task(transfer())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                task.cancel()
                await asyncio.sleep(0.01)
                self.assertFalse(task.done())
                self.assertTrue(paths[0].exists())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(paths[0].exists())

    async def fails(self, code, *, retryable=None, **kwargs):
        with self.assertRaises(media.MediaDownloadError) as caught:
            async with self.download(**kwargs):
                self.fail("unexpectedly yielded an unverified transfer")
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)
        self.assertTrue(caught.exception.__suppress_context__ or caught.exception.__context__ is None)
        if retryable is not None:
            self.assertEqual(caught.exception.retryable, retryable)
        self.assertEqual(list(self.parent.iterdir()), [])

    async def test_streams_preserves_bytes_and_pins_connection_with_original_tls_host(self):
        payload = b"\x00\xffafirstlast"
        wire = response(payload[:3], payload[3:8], payload[8:],
                        headers=b"Content-Length: 12\r\nContent-Type: Image/PNG; private=secret\r\nSet-Cookie: secret\r\n")
        self.dial.return_value = wire
        writes = []
        original_write = media.NamedTemporaryFile

        def open_with_count(**kwargs):
            handle = original_write(**kwargs)
            write = handle.write
            def track(chunk):
                writes.append(len(chunk))
                return write(chunk)
            handle.write = track
            return handle

        keylog = self.parent / "keys.log"
        with patch.object(media, "NamedTemporaryFile", side_effect=open_with_count), \
             patch.dict(os.environ, {"SSLKEYLOGFILE": str(keylog)}):
            async with self.download() as result:
                self.assertEqual(result.path.read_bytes(), payload)
                self.assertEqual(stat.S_IMODE(result.path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(result.path.parent.stat().st_mode), 0o700)
                self.assertEqual(result.size_bytes, len(payload))
                self.assertEqual(result.sha256, hashlib.sha256(payload).hexdigest())
                self.assertEqual(result.declared_content_type, "image/png")
                self.assertGreaterEqual(wire.closed, 1)
        self.assertFalse(result.path.exists())
        self.assertEqual(list(self.parent.iterdir()), [])
        self.assertGreater(len(writes), 1)
        self.assertLessEqual(max(writes), LIMITS.chunk_bytes)
        self.resolve.assert_awaited_once_with(HOST, 443)
        self.dial.assert_awaited_once_with(ADDRESS, 443, 1.0, None, None)
        context, name, timeout = wire.tls[0]
        self.assertEqual((name, timeout), (HOST, 1.0))
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode.name, "CERT_REQUIRED")
        self.assertIsNone(context.keylog_filename)
        self.assertFalse(keylog.exists())
        request = b"".join(wire.writes).lower()
        self.assertIn(b"get /file;parameter?signature=private-signature%2fvalue http/1.1", request)
        self.assertIn(b"host: media.example.invalid", request)
        self.assertNotIn(b"cookie:", request)
        self.assertNotIn(b"authorization:", request)
        self.assertTrue(all(timeout == 2.0 for _, timeout in wire.reads))

    async def test_no_second_dns_lookup_even_if_hostname_would_rebind(self):
        self.resolve.side_effect = [[ip_address(ADDRESS)], [ip_address("127.0.0.1")]]
        calls = []
        async def dial(host, *_):
            calls.append(host)
            self.assertEqual(ip_address(host), ip_address(ADDRESS))
            return response(b"data", headers=b"Content-Length: 4\r\n")
        self.dial.side_effect = dial
        async with self.download():
            pass
        self.assertEqual(calls, [ADDRESS])
        self.resolve.assert_awaited_once()

    async def test_real_anyio_backend_delegates_only_the_numeric_dial_address(self):
        delegate = _real_connect_tcp.__get__(httpcore.AnyIOBackend())
        self.dial.side_effect = delegate
        # Fail at the lowest simulated connection boundary. The production
        # HTTPCore backend must already have selected the validated numeric IP.
        with patch.object(anyio, "connect_tcp", new_callable=AsyncMock) as connect:
            connect.side_effect = OSError(PRIVATE)
            await self.fails("connection_failed", retryable=True)
        connect.assert_awaited_once_with(remote_host=ADDRESS, remote_port=443, local_host=None)
        self.resolve.assert_awaited_once()

    async def test_ipv6_origin_resolution_and_literal_requires_explicit_policy(self):
        address = "2606:4700:4700::1111"
        self.resolve.return_value = [ip_address(address)]
        self.dial.side_effect = lambda *args: response(b"data", headers=b"Content-Length: 4\r\n")
        async with self.download():
            pass
        self.dial.assert_awaited_once_with(address, 443, 1.0, None, None)
        literal_url = f"https://[{address}]:444/file"
        literal_policy = media.MediaOriginPolicy(frozenset({address}), frozenset({444}))
        await self.fails("origin_not_allowed", url=literal_url, policy=literal_policy)
        wire = response(b"data", headers=b"Content-Length: 4\r\n")
        self.dial.side_effect = None
        self.dial.return_value = wire
        with patch.object(media, "_resolve_addresses", wraps=_real_resolver):
            async with self.download(literal_url, policy=replace(literal_policy, allow_ip_literals=True)):
                pass
        self.assertEqual(wire.tls[0][1], address)
        self.assertIn(f"host: [{address}]:444".encode(), b"".join(wire.writes).lower())

    async def test_empty_allowlist_unlisted_host_schemes_ports_and_userinfo_fail_early(self):
        for url, policy, code in [
            (URL, media.MediaOriginPolicy(), "origin_not_allowed"),
            ("https://different.example.invalid/file", POLICY, "origin_not_allowed"),
            (f"http://{HOST}/file", POLICY, "origin_not_allowed"),
            (f"ftp://{HOST}/file", POLICY, "origin_not_allowed"),
            (f"https://{HOST}:444/file", POLICY, "origin_not_allowed"),
            (f"https://{HOST}:65536/file", POLICY, "invalid_url"),
            (f"https://user:password@{HOST}/file", POLICY, "invalid_url"),
            (f"https://@{HOST}/file", POLICY, "invalid_url"),
            (f"https://{HOST}/bad\npath", POLICY, "invalid_url"),
            (f"https://{HOST}/file#ignored", POLICY, "invalid_url"),
        ]:
            with self.subTest(code=code, url=url):
                await self.fails(code, url=url, policy=policy, retryable=False)
        self.resolve.assert_not_awaited()
        self.dial.assert_not_awaited()

    async def test_blocks_nonpublic_networks_even_with_another_public_dns_answer(self):
        for ip in ("10.0.0.1", "127.0.0.1", "169.254.169.254", "100.100.100.200",
                   "168.63.129.16", "192.0.2.1", "240.0.0.1", "224.0.0.1",
                   "::1", "::", "fc00::1", "fe80::1", "ff02::1", "2001:db8::1",
                   "::ffff:127.0.0.1", "64:ff9b::a00:1"):
            with self.subTest(ip=ip):
                self.resolve.return_value = [ip_address(ADDRESS), ip_address(ip)]
                await self.fails("forbidden_address", retryable=False)
        self.dial.assert_not_awaited()

    async def test_metadata_hostname_and_explicit_forbidden_ip_are_rejected_before_dns(self):
        for host in ("metadata.google.internal", "169.254.169.254", "::1"):
            policy = media.MediaOriginPolicy(frozenset({host}), allow_ip_literals=True)
            authority = f"[{host}]" if ":" in host else host
            await self.fails("forbidden_address", url=f"https://{authority}/file", policy=policy)
        self.resolve.assert_not_awaited()
        self.dial.assert_not_awaited()

    async def test_redirect_is_never_followed_and_debug_logs_do_not_reveal_headers(self):
        wire = response(status=b"302 Found",
                        headers=b"Location: https://169.254.169.254/?token=private-token\r\n"
                                b"Set-Cookie: private-token\r\n")
        self.dial.return_value = wire
        # Force tracing even if child loggers filter all records from the scope.
        logger = media.logging.getLogger("httpcore.http11")
        previous = logger.level
        logger.setLevel(media.logging.DEBUG)
        try:
            with self.assertNoLogs("httpcore", level="DEBUG"):
                await self.fails("redirect_blocked", retryable=False)
        finally:
            logger.setLevel(previous)
        self.resolve.assert_awaited_once()
        self.dial.assert_awaited_once()
        self.assertGreaterEqual(wire.closed, 1)

    async def test_content_length_limit_and_stream_limit_with_or_without_length(self):
        limited = replace(LIMITS, max_temporary_bytes=3)
        cases = [
            (response(b"data", headers=b"Content-Length: 4\r\n"), "byte_limit_exceeded", limited),
            (response(b"abc", b"d"), "byte_limit_exceeded", limited),
            (response(b"3\r\nabc\r\n", b"1\r\nd\r\n0\r\n\r\n",
                      headers=b"Transfer-Encoding: chunked\r\n"), "byte_limit_exceeded", limited),
            (response(b"abc", headers=b"Content-Length: 4\r\n"), "incomplete_transfer", LIMITS),
            (response(b"data", headers=b"Content-Length: 4\r\nTransfer-Encoding: chunked\r\n"),
             "invalid_response", LIMITS),
            (response(b"data", headers=b"Content-Encoding: gzip\r\n"), "invalid_response", LIMITS),
            (response(b"", headers=b"Content-Length: 0\r\n"), "empty_file", LIMITS),
            (response(b""), "empty_file", LIMITS),
        ]
        for wire, code, limits in cases:
            with self.subTest(code=code):
                self.dial.return_value = wire
                await self.fails(code, limits=limits)
                self.assertGreaterEqual(wire.closed, 1)

    async def test_an_over_limit_block_is_never_written(self):
        self.dial.return_value = response(b"ab", b"cd")
        original_file = media.NamedTemporaryFile
        written = []

        def track_file(**kwargs):
            handle = original_file(**kwargs)
            original_write = handle.write

            def write(value):
                written.append(value)
                return original_write(value)

            handle.write = write
            return handle

        with patch.object(media, "NamedTemporaryFile", side_effect=track_file):
            await self.fails("byte_limit_exceeded", limits=replace(LIMITS, max_bytes=3))
        self.assertEqual(written, [b"ab"])

    async def test_accepts_bounded_body_without_content_length(self):
        self.dial.return_value = response(b"a", b"bc")
        async with self.download() as result:
            self.assertEqual(result.path.read_bytes(), b"abc")
            self.assertEqual(result.size_bytes, 3)
            self.assertIsNone(result.declared_content_type)

    async def test_transport_failures_are_sanitized_and_never_retried(self):
        self.dial.side_effect = httpcore.ConnectTimeout(PRIVATE)
        await self.fails("connect_timeout", retryable=True)
        self.dial.assert_awaited_once()
        self.dial.reset_mock()
        self.dial.side_effect = httpcore.ConnectError(PRIVATE)
        await self.fails("connection_failed", retryable=True)
        self.dial.assert_awaited_once()
        self.dial.side_effect = None
        for error, code in [(httpcore.ReadTimeout(PRIVATE), "read_timeout"),
                            (httpcore.ReadError(PRIVATE), "incomplete_transfer")]:
            self.dial.reset_mock()
            wire = response(b"part", error, headers=b"Content-Length: 10\r\n")
            self.dial.return_value = wire
            await self.fails(code, retryable=True)
            self.dial.assert_awaited_once()
            self.assertGreaterEqual(wire.closed, 1)
        self.dial.reset_mock()
        self.dial.return_value = response(b"private-token", status=b"503 Service Unavailable")
        await self.fails("invalid_response", retryable=True)
        self.dial.assert_awaited_once()

    async def test_total_timeout_covers_dns_tls_and_slow_body(self):
        limits = replace(LIMITS, total_timeout=0.05)
        async def slow_dns(*args):
            await asyncio.sleep(60)
        self.resolve.side_effect = slow_dns
        await self.fails("total_timeout", limits=limits, retryable=True)
        self.dial.assert_not_awaited()
        self.resolve.side_effect = None

        tls_wire = response(b"abc")
        tls_wire.tls_delay = True
        self.dial.return_value = tls_wire
        await self.fails("total_timeout", limits=limits, retryable=True)
        self.assertGreaterEqual(tls_wire.closed, 1)

        body_wire = response(b"part", None)
        self.dial.return_value = body_wire
        await self.fails("total_timeout", limits=limits, retryable=True)
        self.assertGreaterEqual(body_wire.closed, 1)

    async def test_disk_failure_and_caller_failure_clean_temporary_files(self):
        wire = response(b"abcdef", headers=b"Content-Length: 6\r\n")
        self.dial.return_value = wire
        original_file = media.NamedTemporaryFile

        def open_with_disk_failure(**kwargs):
            handle = original_file(**kwargs)
            handle.write = Mock(side_effect=[2, OSError(PRIVATE)])
            return handle

        with patch.object(media, "NamedTemporaryFile", side_effect=open_with_disk_failure):
            await self.fails("temporary_file_failed", retryable=True)
        self.assertGreaterEqual(wire.closed, 1)

        self.dial.return_value = response(b"abc")
        with self.assertRaisesRegex(RuntimeError, "caller"):
            async with self.download() as result:
                self.assertTrue(result.path.exists())
                raise RuntimeError("caller")
        self.assertFalse(result.path.exists())
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_policy_and_resource_limits_validate_configuration(self):
        for fields in ({"max_bytes": 0}, {"max_temporary_bytes": -1}, {"chunk_bytes": True},
                       {"read_timeout": float("inf")}, {"connect_timeout": float("nan")}, {"total_timeout": 0}):
            with self.assertRaises(ValueError):
                replace(LIMITS, **fields)
        for fields in ({"allowed_ports": frozenset({65536})}, {"allowed_hosts": frozenset({"*.invalid"})},
                       {"allowed_hosts": HOST}, {"allow_ip_literals": 1}):
            with self.assertRaises(ValueError):
                replace(POLICY, **fields)


_real_resolver = media._resolve_addresses
_real_connect_tcp = httpcore.AnyIOBackend.connect_tcp
