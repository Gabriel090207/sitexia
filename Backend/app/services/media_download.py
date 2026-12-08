"""Internal, bounded download of an authorized media origin to private scratch space.

The caller must obtain the URL from an authorized task. This module neither
validates the media format nor publishes the bytes. An executor should bound
concurrent transfers and hold its slot and disk budget until context exit,
including during validation of the downloaded file.
"""
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
import hashlib
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import logging
from pathlib import Path
import re
import socket
import ssl
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import BinaryIO
from urllib.parse import urlsplit

import anyio
import certifi
import httpcore

from app.services.media_transfer_threads import drained_thread


class DownloadErrorCode(StrEnum):
    INVALID_URL = "invalid_url"
    ORIGIN_NOT_ALLOWED = "origin_not_allowed"
    FORBIDDEN_ADDRESS = "forbidden_address"
    REDIRECT_BLOCKED = "redirect_blocked"
    CONNECT_TIMEOUT = "connect_timeout"
    READ_TIMEOUT = "read_timeout"
    TOTAL_TIMEOUT = "total_timeout"
    CONNECTION_FAILED = "connection_failed"
    INVALID_RESPONSE = "invalid_response"
    EMPTY_FILE = "empty_file"
    BYTE_LIMIT_EXCEEDED = "byte_limit_exceeded"
    INCOMPLETE_TRANSFER = "incomplete_transfer"
    TEMPORARY_FILE_FAILED = "temporary_file_failed"


class MediaDownloadError(Exception):
    """Sanitized error. Retryability is advisory for a future executor."""

    def __init__(self, code: DownloadErrorCode, *, retryable: bool = False):
        super().__init__(code.value)
        self.code = code
        self.retryable = retryable


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_CONTENT_TYPE = re.compile(rb"[a-zA-Z0-9!#$%&'*+.^_`|~-]+/[a-zA-Z0-9!#$%&'*+.^_`|~-]+")


def _canonical_host(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or "%" in value:
        raise ValueError("Invalid media origin host")
    value = value.lower()
    try:
        return str(ip_address(value))
    except ValueError:
        pass
    labels = value.split(".")
    if (len(value) > 253 or len(labels) < 2 or not labels[-1][:1].isalpha()
            or any(not _LABEL.fullmatch(label) for label in labels)):
        raise ValueError("Invalid media origin host")
    return value


@dataclass(frozen=True)
class MediaOriginPolicy:
    allowed_hosts: frozenset[str] = frozenset()
    allowed_ports: frozenset[int] = frozenset({443})
    allow_ip_literals: bool = False

    def __post_init__(self):
        if isinstance(self.allowed_hosts, (str, bytes)) or not isinstance(self.allow_ip_literals, bool):
            raise ValueError("Invalid media origin policy")
        hosts = frozenset(_canonical_host(host) for host in self.allowed_hosts)
        ports = tuple(self.allowed_ports)
        if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
            raise ValueError("Invalid media origin port")
        object.__setattr__(self, "allowed_hosts", hosts)
        object.__setattr__(self, "allowed_ports", frozenset(ports))


@dataclass(frozen=True)
class MediaDownloadLimits:
    max_bytes: int
    max_temporary_bytes: int
    chunk_bytes: int
    connect_timeout: float
    read_timeout: float
    total_timeout: float

    def __post_init__(self):
        for value in (self.max_bytes, self.max_temporary_bytes, self.chunk_bytes):
            if type(value) is not int or value <= 0:
                raise ValueError("Media download byte limits must be positive integers")
        for value in (self.connect_timeout, self.read_timeout, self.total_timeout):
            if type(value) not in (int, float) or not 0 < value < float("inf"):
                raise ValueError("Media download timeouts must be positive and finite")

    @property
    def byte_limit(self) -> int:
        return min(self.max_bytes, self.max_temporary_bytes)


@dataclass(frozen=True)
class DownloadedMedia:
    path: Path
    size_bytes: int
    sha256: str
    declared_content_type: str | None


_IPAddress = IPv4Address | IPv6Address
# Deny platform and transition addresses in addition to ipaddress classification.
_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.goog"})
_PLATFORM_OR_TRANSITION_RANGES = tuple(map(ip_network, (
    "168.63.129.16/32", "100.100.100.200/32", "64:ff9b::/96", "64:ff9b:1::/48",
    "2001::/32", "2002::/16",
)))


def _public_address(address: _IPAddress) -> bool:
    if isinstance(address, IPv6Address) and (address.scope_id or address.ipv4_mapped or address.is_site_local):
        return False
    return (address.is_global
            and not (address.is_private or address.is_loopback or address.is_link_local
                     or address.is_reserved or address.is_unspecified or address.is_multicast)
            and not any(address in network for network in _PLATFORM_OR_TRANSITION_RANGES))


def _origin(url: str, policy: MediaOriginPolicy) -> tuple[httpcore.URL, bytes]:
    try:
        if (not isinstance(url, str) or not url.isascii() or "#" in url or "\\" in url
                or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
            raise ValueError
        parts = urlsplit(url)
        if not parts.hostname or "@" in parts.netloc:
            raise ValueError
        host = _canonical_host(parts.hostname)
        port = parts.port if parts.port is not None else 443
        literal = None
        try:
            literal = ip_address(host)
        except ValueError:
            pass
    except ValueError:
        raise MediaDownloadError(DownloadErrorCode.INVALID_URL) from None

    if (parts.scheme != "https" or host not in policy.allowed_hosts or port not in policy.allowed_ports
            or (literal is not None and not policy.allow_ip_literals)):
        raise MediaDownloadError(DownloadErrorCode.ORIGIN_NOT_ALLOWED)
    if host in _METADATA_HOSTS or (literal is not None and not _public_address(literal)):
        raise MediaDownloadError(DownloadErrorCode.FORBIDDEN_ADDRESS)

    target = (parts.path or "/") + ("?" + parts.query if "?" in url else "")
    authority = f"[{host}]" if isinstance(literal, IPv6Address) else host
    if parts.port is not None:
        authority += f":{port}"
    return httpcore.URL(scheme="https", host=host, port=port, target=target), authority.encode("ascii")


async def _resolve_addresses(host: str, port: int) -> list[_IPAddress]:
    try:
        return [ip_address(host)]
    except ValueError:
        pass
    records = await asyncio.get_running_loop().getaddrinfo(
        host + ".", port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
    )
    return [ip_address(sockaddr[0]) for _, _, _, _, sockaddr in records]


class _PinnedNetworkBackend(httpcore.AnyIOBackend):
    """Keep HTTP Host and TLS verification on the original authority, pin TCP."""

    def __init__(self, host: str, port: int, address: _IPAddress):
        self.host = host
        self.port = port
        self.address = address
        self.stream: httpcore.AsyncNetworkStream | None = None

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if (host, port) != (self.host, self.port):
            raise MediaDownloadError(DownloadErrorCode.FORBIDDEN_ADDRESS)
        # AnyIO treats numeric IPs as socket addresses without resolving DNS.
        self.stream = await super().connect_tcp(str(self.address), port, timeout, None, socket_options)
        return self.stream


# HTTPCore DEBUG tracing can contain raw request/response headers and exceptions.
# Filter only the execution context of this downloader, including during cleanup.
_private_download = ContextVar("private_media_download", default=False)


class _PrivateDownloadLogs(logging.Filter):
    def filter(self, record):
        return not _private_download.get()


for _logger_name in ("httpcore.connection", "httpcore.http11"):
    logging.getLogger(_logger_name).addFilter(_PrivateDownloadLogs())


def _response_metadata(response: httpcore.Response, byte_limit: int) -> tuple[int | None, str | None]:
    if 300 <= response.status < 400:
        raise MediaDownloadError(DownloadErrorCode.REDIRECT_BLOCKED)
    if response.status != 200:
        raise MediaDownloadError(DownloadErrorCode.INVALID_RESPONSE,
                                 retryable=response.status in (408, 425, 429) or 500 <= response.status < 600)
    headers: dict[bytes, list[bytes]] = {}
    for name, value in response.headers:
        headers.setdefault(name.lower(), []).append(value.strip())
    if [value.lower() for value in headers.get(b"content-encoding", [b"identity"])] != [b"identity"]:
        raise MediaDownloadError(DownloadErrorCode.INVALID_RESPONSE)

    lengths = headers.get(b"content-length", [])
    expected_size = None
    if lengths:
        if len(lengths) != 1 or not lengths[0].isdigit() or b"transfer-encoding" in headers:
            raise MediaDownloadError(DownloadErrorCode.INVALID_RESPONSE)
        size = lengths[0].lstrip(b"0") or b"0"
        maximum = str(byte_limit).encode("ascii")
        if (len(size), size) > (len(maximum), maximum):
            raise MediaDownloadError(DownloadErrorCode.BYTE_LIMIT_EXCEEDED)
        expected_size = int(size)
    types = headers.get(b"content-type", [])
    mime = types[0].split(b";", 1)[0].strip() if len(types) == 1 else b""
    declared_type = mime.lower().decode("ascii") if len(mime) <= 127 and _CONTENT_TYPE.fullmatch(mime) else None
    return expected_size, declared_type


def _check_deadline(deadline: float):
    if asyncio.get_running_loop().time() >= deadline:
        raise MediaDownloadError(DownloadErrorCode.TOTAL_TIMEOUT, retryable=True)


def _write_block(file, block, chunk_bytes, digest):
    for offset in range(0, len(block), chunk_bytes):
        chunk = block[offset:offset + chunk_bytes]
        if file.write(chunk) != len(chunk):
            raise MediaDownloadError(DownloadErrorCode.TEMPORARY_FILE_FAILED, retryable=True)
        digest.update(chunk)


async def _write_response(response: httpcore.Response, file: BinaryIO, limits: MediaDownloadLimits,
                          deadline: float) -> DownloadedMedia:
    expected, content_type = _response_metadata(response, limits.byte_limit)
    size = 0
    digest = hashlib.sha256()
    try:
        async for block in response.aiter_stream():
            _check_deadline(deadline)
            if len(block) > limits.byte_limit - size:
                raise MediaDownloadError(DownloadErrorCode.BYTE_LIMIT_EXCEEDED)
            if expected is not None and len(block) > expected - size:
                raise MediaDownloadError(DownloadErrorCode.INCOMPLETE_TRANSFER)
            await drained_thread(_write_block, file, block, limits.chunk_bytes, digest)
            size += len(block)
            _check_deadline(deadline)
    except (httpcore.ReadError, httpcore.RemoteProtocolError):
        raise MediaDownloadError(DownloadErrorCode.INCOMPLETE_TRANSFER, retryable=True) from None
    if expected is not None and size != expected:
        raise MediaDownloadError(DownloadErrorCode.INCOMPLETE_TRANSFER, retryable=True)
    if size == 0:
        raise MediaDownloadError(DownloadErrorCode.EMPTY_FILE)
    return DownloadedMedia(Path(file.name), size, digest.hexdigest(), content_type)


def _tls_context():
    # Explicit TLS context avoids inheriting SSLKEYLOGFILE.
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.verify_flags |= ssl.VERIFY_X509_STRICT | ssl.VERIFY_X509_PARTIAL_CHAIN
    tls.load_default_certs()
    tls.load_verify_locations(certifi.where())
    return tls


async def _transfer(url: httpcore.URL, authority: bytes, file: BinaryIO, limits: MediaDownloadLimits,
                    deadline: float) -> DownloadedMedia:
    token = _private_download.set(True)
    try:
        async with asyncio.timeout_at(deadline):
            host, port = url.host.decode("ascii"), url.origin.port
            try:
                addresses = await _resolve_addresses(host, port)
            except (OSError, ValueError):
                raise MediaDownloadError(DownloadErrorCode.CONNECTION_FAILED, retryable=True) from None
            if not addresses:
                raise MediaDownloadError(DownloadErrorCode.CONNECTION_FAILED, retryable=True)
            if any(not _public_address(address) for address in addresses):
                raise MediaDownloadError(DownloadErrorCode.FORBIDDEN_ADDRESS)

            # Select one validated address per attempt. No second resolution or fallback.
            backend = _PinnedNetworkBackend(host, port, addresses[0])
            tls = await drained_thread(_tls_context)
            try:
                async with httpcore.AsyncConnectionPool(ssl_context=tls, network_backend=backend, retries=0,
                                                        max_connections=1, max_keepalive_connections=0) as pool:
                    async with pool.stream(
                        "GET", url,
                        headers=[(b"Host", authority), (b"Accept-Encoding", b"identity"), (b"Connection", b"close")],
                        extensions={"timeout": {"connect": limits.connect_timeout, "write": limits.connect_timeout,
                                                "pool": limits.connect_timeout, "read": limits.read_timeout}},
                    ) as response:
                        return await _write_response(response, file, limits, deadline)
            finally:
                # Covers cancellation during TLS, before the pool owns the stream.
                if backend.stream is not None:
                    with anyio.CancelScope(shield=True):
                        await backend.stream.aclose()
    except httpcore.ConnectTimeout:
        raise MediaDownloadError(DownloadErrorCode.CONNECT_TIMEOUT, retryable=True) from None
    except httpcore.ReadTimeout:
        raise MediaDownloadError(DownloadErrorCode.READ_TIMEOUT, retryable=True) from None
    except TimeoutError:
        raise MediaDownloadError(DownloadErrorCode.TOTAL_TIMEOUT, retryable=True) from None
    except (httpcore.NetworkError, httpcore.TimeoutException):
        raise MediaDownloadError(DownloadErrorCode.CONNECTION_FAILED, retryable=True) from None
    except (httpcore.ProtocolError, httpcore.UnsupportedProtocol):
        raise MediaDownloadError(DownloadErrorCode.INVALID_RESPONSE) from None
    finally:
        _private_download.reset(token)


@asynccontextmanager
async def download_media(
    source_url: str,
    *,
    policy: MediaOriginPolicy,
    limits: MediaDownloadLimits,
    temporary_parent: Path | None = None,
) -> AsyncIterator[DownloadedMedia]:
    """Yield complete bytes for validation; own and remove the file on context exit.

    The caller supplies only an internal origin selected from an authorized task
    and may use the path only while inside this context.
    """
    origin, authority = _origin(source_url, policy)
    deadline = asyncio.get_running_loop().time() + limits.total_timeout
    try:
        scratch = TemporaryDirectory(prefix="xia-media-", dir=temporary_parent)
    except OSError:
        raise MediaDownloadError(DownloadErrorCode.TEMPORARY_FILE_FAILED, retryable=True) from None
    try:
        try:
            with NamedTemporaryFile(prefix="body-", dir=scratch.name, delete=False) as file:
                downloaded = await _transfer(origin, authority, file, limits, deadline)
                await drained_thread(file.flush)
            _check_deadline(deadline)
        except OSError:
            raise MediaDownloadError(DownloadErrorCode.TEMPORARY_FILE_FAILED, retryable=True) from None
        yield downloaded
    finally:
        try:
            scratch.cleanup()
        except OSError:
            raise MediaDownloadError(DownloadErrorCode.TEMPORARY_FILE_FAILED, retryable=True) from None
