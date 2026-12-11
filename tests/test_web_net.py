"""Hermetic offline tests for SSRF protection, DNS rebinding pinning, proxies, and streaming."""

from __future__ import annotations

import gc
import gzip
import http.server
import os
import socket
import threading
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from personal_agent.tools.web_net import (
    MAX_FETCH_BYTES,
    FetchError,
    FetchTimeoutError,
    SSRFError,
    fetch_url,
    is_disallowed_ip,
    validate_url_syntax,
)


@contextmanager
def _running_server(
    host: str, handler_cls: type[http.server.BaseHTTPRequestHandler]
) -> Iterator[tuple[http.server.ThreadingHTTPServer, int]]:
    srv = http.server.ThreadingHTTPServer((host, 0), handler_cls)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv, port
    finally:
        srv.shutdown()
        srv.server_close()


def test_is_disallowed_ip_blocks_private_special_and_tunnel_vectors() -> None:
    blocked = [
        "127.0.0.1",
        "127.0.0.2",
        "0.0.0.0",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "100.127.255.254",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "::",
        "fc00::1",
        "fd12:3456::1",
        "fe80::1",
        "fe80::1%eth0",
        "fe80::1%1",
        "ff02::1",
        "64:ff9b::127.0.0.1",
        "64:ff9b:1::10.0.0.1",
        "::127.0.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.1",
        "2002:7f00:0001::1",
        "2001::1",
    ]
    for ip in blocked:
        assert is_disallowed_ip(ip) is True, f"Expected {ip!r} to be blocked"

    allowed = ["8.8.8.8", "1.1.1.1", "93.184.216.34", "2606:4700:4700::1111"]
    for ip in allowed:
        assert is_disallowed_ip(ip) is False, f"Expected {ip!r} to be allowed"

    # allow_private permits private/loopback IPs while still rejecting % zone IDs
    assert is_disallowed_ip("127.0.0.1", allow_private=True) is False
    assert is_disallowed_ip("::1", allow_private=True) is False
    assert is_disallowed_ip("fe80::1%eth0", allow_private=True) is True


def test_scheme_and_url_validation() -> None:
    bad_urls = [
        "file:///etc/passwd",
        "ftp://example.com/a",
        "gopher://127.0.0.1:6379/_INFO",
        "data:text/plain,hello",
        "javascript:alert(1)",
        "http:///nohost",
        "http://0177.0.0.1/",
        "http://[fe80::1%25eth0]/",
        "http://\t127.0.0.1/",
    ]
    for url in bad_urls:
        with pytest.raises(SSRFError):
            validate_url_syntax(url)

    ok = validate_url_syntax("HTTPS://example.com/path?a=1")
    assert ok.scheme == "https"
    assert ok.host == "example.com"


def test_dns_rebinding_toctou_pinning_and_mixed_dns() -> None:
    victim_hits: list[str] = []
    public_hits: list[tuple[str, str]] = []

    class VictimHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            victim_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"SECRET_METADATA")

        def log_message(self, *args: Any) -> None:
            pass

    class PublicHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            host_hdr = self.headers.get("Host", "")
            public_hits.append((self.path, host_hdr))
            if self.path == "/redir-victim":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{victim_port}/steal")
                self.end_headers()
            elif self.path == "/redir-file":
                self.send_response(302)
                self.send_header("Location", "file:///etc/passwd")
                self.end_headers()
            elif self.path == "/redir-loop":
                self.send_response(302)
                self.send_header("Location", "/redir-loop")
                self.end_headers()
            elif self.path == "/redir-rebind":
                self.send_response(302)
                self.send_header("Location", f"http://rebind.example.test:{public_port}/ok")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"PUBLIC_OK")

        def log_message(self, *args: Any) -> None:
            pass

    with (
        _running_server("127.0.0.1", VictimHandler) as (_vs, victim_port),
        _running_server("127.0.0.2", PublicHandler) as (_ps, public_port),
    ):
        lookups = {"n": 0}

        def rebind_resolver(host: str, port: int, **_kw: Any) -> list[Any]:
            if host == "rebind.example.test":
                lookups["n"] += 1
                ip = "127.0.0.2" if lookups["n"] == 1 else "127.0.0.1"
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]
            if host == "safe.example.test":
                return [
                    (
                        socket.AF_INET,
                        socket.SOCK_STREAM,
                        socket.IPPROTO_TCP,
                        "",
                        ("127.0.0.2", port),
                    )
                ]
            if host == "mixed.example.test":
                return [
                    (
                        socket.AF_INET,
                        socket.SOCK_STREAM,
                        socket.IPPROTO_TCP,
                        "",
                        ("127.0.0.2", port),
                    ),
                    (
                        socket.AF_INET,
                        socket.SOCK_STREAM,
                        socket.IPPROTO_TCP,
                        "",
                        ("127.0.0.1", port),
                    ),
                ]
            raise OSError(f"Unexpected host {host}")

        # 1. Single lookup + pinned sockaddr avoids TOCTOU rebinding to victim
        resp = fetch_url(
            f"http://rebind.example.test:{public_port}/ok",
            resolver=rebind_resolver,
            test_allow_ips={"127.0.0.2"},
        )
        assert resp.status_code == 200
        assert resp.body == b"PUBLIC_OK"
        assert lookups["n"] == 1
        assert len(victim_hits) == 0
        assert public_hits[-1] == ("/ok", f"rebind.example.test:{public_port}")

        # 2. Mixed public + private DNS response fails closed before any connection
        public_hits.clear()
        with pytest.raises(SSRFError):
            fetch_url(
                f"http://mixed.example.test:{public_port}/x",
                resolver=rebind_resolver,
                test_allow_ips={"127.0.0.2"},
            )
        assert len(public_hits) == 0
        assert len(victim_hits) == 0

        # 3. Redirects to internal IP, file://, and infinite loops are blocked
        for bad_path in ("/redir-victim", "/redir-file", "/redir-loop"):
            with pytest.raises(SSRFError):
                fetch_url(
                    f"http://safe.example.test:{public_port}{bad_path}",
                    resolver=rebind_resolver,
                    test_allow_ips={"127.0.0.2"},
                )
            assert len(victim_hits) == 0

        # 4. Redirect to rebind domain re-pins cleanly on hop 2
        lookups["n"] = 0
        resp_redir = fetch_url(
            f"http://safe.example.test:{public_port}/redir-rebind",
            resolver=rebind_resolver,
            test_allow_ips={"127.0.0.2"},
        )
        assert resp_redir.status_code == 200
        assert resp_redir.body == b"PUBLIC_OK"
        assert lookups["n"] == 1
        assert len(victim_hits) == 0


def test_proxy_mode_vs_direct_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy_seen: list[str] = []

    class ProxyHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            proxy_seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"VIA_PROXY")

        def log_message(self, *args: Any) -> None:
            pass

    with _running_server("127.0.0.1", ProxyHandler) as (_ps, proxy_port):
        proxy_url = f"http://127.0.0.1:{proxy_port}"

        # Even in proxy mode, literal private IPs, localhost, and bad schemes are blocked pre-proxy
        for blocked in (
            "http://127.0.0.1/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:127.0.0.1]/secret",
            "http://localhost/admin",
            "file:///etc/passwd",
        ):
            with pytest.raises(SSRFError):
                fetch_url(blocked, proxy=proxy_url, allow_private=False)
        assert proxy_seen == []

        # Public URL succeeds via explicit proxy without client DNS resolution
        resp = fetch_url("http://example.invalid/hello", proxy=proxy_url, allow_private=False)
        assert resp.body == b"VIA_PROXY"
        assert proxy_seen == ["http://example.invalid/hello"]

        # trust_env=True picks up HTTP_PROXY; trust_env=False ignores it
        proxy_seen.clear()
        monkeypatch.setenv("HTTP_PROXY", proxy_url)
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)

        resp_env = fetch_url("http://example.invalid/env", trust_env=True, allow_private=False)
        assert resp_env.body == b"VIA_PROXY"
        assert proxy_seen == ["http://example.invalid/env"]

        # With trust_env=False, direct mode rejects private target without calling proxy
        proxy_seen.clear()
        with pytest.raises((SSRFError, FetchError)):
            fetch_url("http://127.0.0.1/blocked", trust_env=False, allow_private=False)
        assert proxy_seen == []
        assert os.environ.get("HTTP_PROXY") == proxy_url


def test_gzip_bomb_and_infinite_chunked_capped_at_5_mib() -> None:
    # 12 MiB of zeros compresses to ~12 KiB gzip payload
    bomb_bytes = gzip.compress(b"A" * (12 * 1024 * 1024), compresslevel=9)
    deflate_bytes = zlib.compress(b"hello deflate" * 100)

    class StreamHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            if self.path == "/gzip-bomb":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(bomb_bytes)))
                self.end_headers()
                self.wfile.write(bomb_bytes)
            elif self.path == "/deflate":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Encoding", "deflate")
                self.send_header("Content-Length", str(len(deflate_bytes)))
                self.end_headers()
                self.wfile.write(deflate_bytes)
            elif self.path == "/infinite-chunked":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunk = b"B" * 32768
                frame = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
                try:
                    for _ in range(512):  # 16 MiB total if unread
                        self.wfile.write(frame)
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass

        def log_message(self, *args: Any) -> None:
            pass

    def count_live_sockets() -> int:
        gc.collect()
        return sum(
            1 for obj in gc.get_objects() if isinstance(obj, socket.socket) and obj.fileno() != -1
        )

    with _running_server("127.0.0.1", StreamHandler) as (_srv, port):
        gc.collect()
        base_sockets = count_live_sockets()

        resp_bomb = fetch_url(f"http://127.0.0.1:{port}/gzip-bomb", allow_private=True)
        assert len(resp_bomb.body) == MAX_FETCH_BYTES
        assert resp_bomb.truncated is True
        assert resp_bomb.body == b"A" * MAX_FETCH_BYTES

        resp_chunked = fetch_url(f"http://127.0.0.1:{port}/infinite-chunked", allow_private=True)
        assert len(resp_chunked.body) == MAX_FETCH_BYTES
        assert resp_chunked.truncated is True

        resp_deflate = fetch_url(f"http://127.0.0.1:{port}/deflate", allow_private=True)
        assert resp_deflate.truncated is False
        assert resp_deflate.body == b"hello deflate" * 100

        time.sleep(0.05)
        assert count_live_sockets() <= base_sockets


def test_wall_clock_watchdog_aborts_slow_stall() -> None:
    class SlowHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "1024")
            self.end_headers()
            try:
                self.wfile.write(b"first-chunk")
                self.wfile.flush()
                time.sleep(2.0)
            except OSError:
                pass

        def log_message(self, *args: Any) -> None:
            pass

    with _running_server("127.0.0.1", SlowHandler) as (_srv, port):
        started = time.monotonic()
        with pytest.raises(FetchTimeoutError):
            fetch_url(
                f"http://127.0.0.1:{port}/stall",
                allow_private=True,
                timeout_seconds=0.35,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 1.2
