"""SSRF-safe HTTP client with DNS pinning, hop-by-hop redirects, and bounded streaming."""

from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
import time
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpcore2
import httpx2
from httpx2._utils import get_environment_proxies

MAX_FETCH_BYTES = 5 * 1024 * 1024  # 5 MiB decompressed cap
MAX_FETCH_SECONDS = 20.0
MAX_REDIRECTS = 5

DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_READ_TIMEOUT = 5.0
DEFAULT_WRITE_TIMEOUT = 5.0
DEFAULT_POOL_TIMEOUT = 5.0

RAW_CHUNK_SIZE = 16_384
DECODE_STEP_BYTES = 65_536
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; personal-agent/0.1)"

_EXTRA_BLOCKED_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT (RFC 6598)
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64 (RFC 6052)
    ipaddress.ip_network("64:ff9b:1::/48"),  # Local-use NAT64 (RFC 8215)
    ipaddress.ip_network("::/96"),  # Deprecated IPv4-compatible IPv6
)


class FetchError(Exception):
    """Base error for web network failures."""


class SSRFError(FetchError):
    """Raised when a URL, redirect, or resolved IP violates SSRF policy."""


class FetchTimeoutError(FetchError):
    """Raised when a fetch exceeds its per-operation or wall-clock timeout."""


@dataclass(frozen=True, slots=True)
class FetchedResponse:
    """Result of a bounded HTTP fetch."""

    url: str
    final_url: str
    status_code: int
    headers: dict[str, str]
    content_type: str
    body: bytes
    truncated: bool
    raw_bytes_downloaded: int


def _strip_ipv6_brackets(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def is_disallowed_ip(
    raw_ip: str | ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool = False,
) -> bool:
    """Return True if the IP address is scoped, non-global, or reserved.

    Raises ValueError if a string is not a valid IP literal (unless it contains '%').
    """
    if isinstance(raw_ip, str):
        clean = _strip_ipv6_brackets(raw_ip.strip())
        if "%" in clean:
            return True
        ip = ipaddress.ip_address(clean)
    else:
        ip = raw_ip
        if "%" in str(ip):
            return True

    if allow_private:
        return False

    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_disallowed_ip(ip.ipv4_mapped, allow_private=allow_private)
        if ip.sixtofour is not None:
            return is_disallowed_ip(ip.sixtofour, allow_private=allow_private)
        if ip.teredo is not None:
            return any(is_disallowed_ip(t_ip, allow_private=allow_private) for t_ip in ip.teredo)

    for net in _EXTRA_BLOCKED_NETS:
        if ip.version == net.version and ip in net:
            return True

    is_public = ip.is_global and not (
        ip.is_multicast
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
    )
    return not is_public


def validate_ip(
    raw_ip: str,
    *,
    allow_private: bool = False,
    test_allow_ips: set[str] | None = None,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse and validate an IP literal against SSRF policy, raising SSRFError if blocked."""
    clean = _strip_ipv6_brackets(raw_ip.strip())
    if "%" in clean:
        raise SSRFError(f"Blocked scoped IPv6 address: {raw_ip!r}")

    ip = ipaddress.ip_address(clean)
    if test_allow_ips and str(ip) in test_allow_ips:
        return ip
    if is_disallowed_ip(ip, allow_private=allow_private):
        raise SSRFError(f"Blocked non-public IP: {ip}")
    return ip


def validate_url_syntax(raw_url: str) -> httpx2.URL:
    """Validate URL syntax and enforce the http/https scheme allowlist."""
    try:
        url = httpx2.URL(raw_url)
    except httpx2.InvalidURL as exc:
        raise SSRFError(f"Invalid URL: {exc}") from exc

    if url.scheme not in ("http", "https"):
        raise SSRFError(f"Blocked URL scheme: {url.scheme!r}")
    if not url.host:
        raise SSRFError("URL missing host")
    if "%" in url.host:
        raise SSRFError(f"Blocked scoped or percent-encoded host: {url.host!r}")
    return url


def _is_disallowed_proxy_host(host: str, *, allow_private: bool) -> bool:
    """Validate literal IPs and local hostnames before forwarding through a proxy."""
    clean = _strip_ipv6_brackets(host.strip())
    if "%" in clean:
        return True
    try:
        return is_disallowed_ip(clean, allow_private=allow_private)
    except ValueError:
        pass
    if not allow_private:
        lowered = clean.rstrip(".").lower()
        if lowered in ("localhost", "localhost.localdomain") or lowered.endswith(
            (".localhost", ".local")
        ):
            return True
    return False


def resolve_and_validate(
    host: str,
    port: int,
    *,
    allow_private: bool = False,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
    test_allow_ips: set[str] | None = None,
) -> list[tuple[int, int, int, str, tuple[Any, ...]]]:
    """Resolve host once and validate EVERY returned address (fail closed)."""
    clean_host = _strip_ipv6_brackets(host.strip())
    if "%" in clean_host:
        raise SSRFError(f"Blocked scoped IPv6 host: {host!r}")

    try:
        ip = validate_ip(clean_host, allow_private=allow_private, test_allow_ips=test_allow_ips)
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        sockaddr: tuple[Any, ...] = (
            (str(ip), port, 0, 0) if family == socket.AF_INET6 else (str(ip), port)
        )
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]
    except ValueError:
        pass

    try:
        infos = resolver(clean_host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError(f"DNS resolution failed for {host!r}: {exc}") from exc

    if not infos:
        raise FetchError(f"DNS resolution returned no addresses for {host!r}")

    for info in infos:
        ip_str = info[4][0]
        validate_ip(ip_str, allow_private=allow_private, test_allow_ips=test_allow_ips)

    return infos


class SafeSyncBackend(httpcore2.SyncBackend):
    """Network backend that resolves DNS once, validates all IPs, and pins sockaddr."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        resolver: Callable[..., list[Any]] = socket.getaddrinfo,
        test_allow_ips: set[str] | None = None,
    ) -> None:
        self._allow_private = allow_private
        self._resolver = resolver
        self._test_allow_ips = test_allow_ips

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[tuple[int, int, int | bytes]] | None = None,
    ) -> httpcore2.NetworkStream:
        infos = resolve_and_validate(
            host,
            port,
            allow_private=self._allow_private,
            resolver=self._resolver,
            test_allow_ips=self._test_allow_ips,
        )
        source_address = None if local_address is None else (local_address, 0)
        last_exc: BaseException | None = None

        for family, socktype, proto, _canon, sockaddr in infos:
            sock: socket.socket | None = None
            try:
                sock = socket.socket(family, socktype, proto)
                if timeout is not None:
                    sock.settimeout(timeout)
                if source_address is not None:
                    sock.bind(source_address)
                if socket_options:
                    for opt in socket_options:
                        sock.setsockopt(*opt)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.connect(sockaddr)
                return httpcore2._backends.sync.SyncStream(sock)
            except TimeoutError as exc:
                if sock is not None:
                    sock.close()
                last_exc = httpcore2.ConnectTimeout(str(exc))
            except OSError as exc:
                if sock is not None:
                    sock.close()
                last_exc = httpcore2.ConnectError(str(exc))

        assert last_exc is not None
        raise last_exc


class SafeHTTPTransport(httpx2.HTTPTransport):
    """HTTP transport backed by SafeSyncBackend with pooling and retries disabled."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        resolver: Callable[..., list[Any]] = socket.getaddrinfo,
        test_allow_ips: set[str] | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("trust_env", False)
        kwargs.setdefault("retries", 0)
        kwargs.setdefault("limits", httpx2.Limits(max_keepalive_connections=0))
        super().__init__(**kwargs)
        self._pool._network_backend = SafeSyncBackend(
            allow_private=allow_private,
            resolver=resolver,
            test_allow_ips=test_allow_ips,
        )


def _make_decompressor(encoding: str) -> Any:
    enc = encoding.lower().strip()
    if enc in ("", "identity"):
        return None
    if enc in ("gzip", "x-gzip"):
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    if enc == "deflate":
        return zlib.decompressobj(zlib.MAX_WBITS)
    raise FetchError(f"Unsupported Content-Encoding: {encoding!r}")


def _decompress_bounded(
    decomp: Any,
    raw: bytes,
    buf: bytearray,
    total: int,
    max_bytes: int,
    encoding: str,
) -> tuple[Any, int, bool]:
    """Decompress one raw chunk using bounded max_length slices."""
    pending = raw
    while pending:
        remaining = max_bytes - total
        if remaining <= 0:
            return decomp, total, True
        step_limit = min(DECODE_STEP_BYTES, remaining + 1)
        try:
            out = decomp.decompress(pending, max_length=step_limit)
        except zlib.error:
            if encoding == "deflate" and total == 0:
                decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                out = decomp.decompress(pending, max_length=step_limit)
                encoding = "deflate-raw"
            else:
                raise
        if len(out) > remaining:
            buf.extend(out[:remaining])
            return decomp, total + remaining, True
        buf.extend(out)
        total += len(out)
        next_pending = decomp.unconsumed_tail
        if not out and next_pending == pending:
            break
        pending = next_pending
    return decomp, total, False


def _read_bounded_body(
    resp: httpx2.Response,
    *,
    max_bytes: int,
    deadline: float,
    timeout_seconds: float,
) -> tuple[bytes, bool]:
    """Stream response body via iter_raw + bounded zlib decompression under a watchdog timer."""
    encoding = resp.headers.get("content-encoding", "").lower().strip()
    decomp = _make_decompressor(encoding)

    buf = bytearray()
    total = 0
    truncated = False

    watchdog_fired = threading.Event()

    def _abort() -> None:
        watchdog_fired.set()
        try:
            resp.close()
        except Exception:
            pass

    remaining_time = max(0.01, deadline - time.monotonic())
    timer = threading.Timer(remaining_time, _abort)
    timer.daemon = True
    timer.start()

    try:
        for raw in resp.iter_raw(chunk_size=RAW_CHUNK_SIZE):
            if time.monotonic() > deadline:
                raise FetchTimeoutError(f"Request exceeded {timeout_seconds:.1f}s deadline")
            if decomp is None:
                remaining = max_bytes - total
                if len(raw) > remaining:
                    if remaining > 0:
                        buf.extend(raw[:remaining])
                        total += remaining
                    truncated = True
                    break
                buf.extend(raw)
                total += len(raw)
                continue

            decomp, total, truncated = _decompress_bounded(
                decomp, raw, buf, total, max_bytes, encoding
            )
            if truncated:
                break

        if not truncated and decomp is not None:
            remaining = max_bytes - total
            if remaining > 0:
                tail = decomp.flush(remaining + 1)
                if len(tail) > remaining:
                    buf.extend(tail[:remaining])
                    total += remaining
                    truncated = True
                else:
                    buf.extend(tail)
                    total += len(tail)
    except FetchTimeoutError:
        raise
    except zlib.error as exc:
        raise FetchError(f"Failed to decompress {encoding!r} response: {exc}") from exc
    except httpx2.TimeoutException as exc:
        raise FetchTimeoutError(f"Request timed out: {exc}") from exc
    except (httpx2.HTTPError, OSError, ValueError) as exc:
        if watchdog_fired.is_set() or time.monotonic() > deadline:
            raise FetchTimeoutError(f"Request exceeded {timeout_seconds:.1f}s deadline") from exc
        raise FetchError(f"Network error reading response body: {exc}") from exc
    finally:
        timer.cancel()

    return bytes(buf), truncated


def _build_proxy_mounts(
    *,
    proxy: str | None,
    trust_env: bool,
    verify: ssl.SSLContext | str | bool,
    limits: httpx2.Limits,
) -> dict[str, httpx2.BaseTransport | None]:
    if proxy is not None and proxy.strip():
        validate_url_syntax(proxy.strip())
        return {
            "all://": httpx2.HTTPTransport(
                proxy=proxy.strip(),
                verify=verify,
                trust_env=False,
                retries=0,
                limits=limits,
            )
        }
    if trust_env:
        mounts: dict[str, httpx2.BaseTransport | None] = {}
        for pattern, env_proxy in get_environment_proxies().items():
            if env_proxy is None:
                mounts[pattern] = None
            else:
                mounts[pattern] = httpx2.HTTPTransport(
                    proxy=env_proxy,
                    verify=verify,
                    trust_env=False,
                    retries=0,
                    limits=limits,
                )
        return mounts
    return {}


def fetch_url(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
    data: dict[str, str] | None = None,
    json_body: Any = None,
    allow_private: bool = False,
    proxy: str | None = None,
    trust_env: bool = False,
    max_bytes: int = MAX_FETCH_BYTES,
    timeout_seconds: float = MAX_FETCH_SECONDS,
    max_redirects: int = MAX_REDIRECTS,
    verify: ssl.SSLContext | str | bool = True,
    resolver: Callable[..., list[Any]] = socket.getaddrinfo,
    test_allow_ips: set[str] | None = None,
) -> FetchedResponse:
    """Perform an SSRF-safe, bounded HTTP request with hop-by-hop redirect validation."""
    current = validate_url_syntax(url)
    req_method = method.upper()
    req_headers: dict[str, str] = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept-Encoding": "gzip, deflate",
    }
    if headers:
        req_headers.update(headers)

    limits = httpx2.Limits(max_keepalive_connections=0)
    direct_transport = SafeHTTPTransport(
        allow_private=allow_private,
        resolver=resolver,
        test_allow_ips=test_allow_ips,
        verify=verify,
        limits=limits,
    )
    mounts = _build_proxy_mounts(
        proxy=proxy,
        trust_env=trust_env,
        verify=verify,
        limits=limits,
    )

    deadline = time.monotonic() + timeout_seconds
    cur_params = params
    cur_data = data
    cur_json = json_body

    with httpx2.Client(
        transport=direct_transport,
        mounts=mounts,
        follow_redirects=False,
        trust_env=False,
        verify=verify,
    ) as client:
        for _hop in range(max_redirects + 1):
            remaining_s = deadline - time.monotonic()
            if remaining_s <= 0:
                raise FetchTimeoutError(f"Request exceeded {timeout_seconds:.1f}s deadline")

            if client._transport_for_url(current) is not direct_transport:
                if _is_disallowed_proxy_host(current.host, allow_private=allow_private):
                    raise SSRFError(f"Blocked non-public host before proxy: {current.host!r}")

            hop_timeout = httpx2.Timeout(
                connect=min(DEFAULT_CONNECT_TIMEOUT, remaining_s),
                read=min(DEFAULT_READ_TIMEOUT, remaining_s),
                write=min(DEFAULT_WRITE_TIMEOUT, remaining_s),
                pool=min(DEFAULT_POOL_TIMEOUT, remaining_s),
            )

            try:
                with client.stream(
                    req_method,
                    current,
                    headers=req_headers,
                    params=cur_params,
                    data=cur_data,
                    json=cur_json,
                    timeout=hop_timeout,
                ) as resp:
                    if resp.is_redirect:
                        loc = resp.headers.get("location")
                        if loc:
                            current = validate_url_syntax(str(current.join(loc)))
                            if resp.status_code in (301, 302, 303) and req_method == "POST":
                                req_method = "GET"
                                cur_params = None
                                cur_data = None
                                cur_json = None
                            elif resp.status_code in (307, 308):
                                cur_params = None
                            continue

                    body, truncated = _read_bounded_body(
                        resp,
                        max_bytes=max_bytes,
                        deadline=deadline,
                        timeout_seconds=timeout_seconds,
                    )
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return FetchedResponse(
                        url=url,
                        final_url=str(resp.url),
                        status_code=resp.status_code,
                        headers=resp_headers,
                        content_type=resp_headers.get("content-type", ""),
                        body=body,
                        truncated=truncated,
                        raw_bytes_downloaded=resp.num_bytes_downloaded,
                    )
            except SSRFError:
                raise
            except FetchTimeoutError:
                raise
            except FetchError:
                raise
            except httpx2.TimeoutException as exc:
                raise FetchTimeoutError(f"Request timed out: {exc}") from exc
            except httpx2.HTTPError as exc:
                raise FetchError(f"HTTP request failed: {exc}") from exc

    raise SSRFError(f"Exceeded max redirects ({max_redirects})")
