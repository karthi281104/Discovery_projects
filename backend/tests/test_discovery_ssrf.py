import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpcore
import httpx
import pytest

from app.discovery.fetcher import (
    PinnedIPNetworkBackend,
    ResponseSizeLimitError,
    SafeFetcher,
    SSRFProtectionError,
    resolve_and_validate_url,
    validate_url_safety,
)


def _fake_getaddrinfo(ip_map: dict[str, list[str]]):
    def _resolver(host, port, *args, **kwargs):
        ips = ip_map.get(host, [])
        if not ips:
            raise socket.gaierror(f"Name or service not known: {host}")
        results = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port or 0, 0, 0) if family == socket.AF_INET6 else (ip, port or 0)
            results.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
        return results

    return _resolver


def test_ssrf_blocks_loopback_private_link_local_multicast_reserved_and_ipv4_mapped():
    forbidden_urls = [
        # Loopback
        "http://127.0.0.1/admin",
        "http://127.0.0.2:8000/events",
        "http://localhost:8000/api",
        "http://[::1]/admin",
        # Private RFC1918 & IPv6 ULA
        "http://10.0.0.1/events",
        "http://192.168.1.1/feed.xml",
        "http://172.16.0.5/api/events",
        "http://[fc00::1]/internal",
        "http://[fd12:3456::1]/internal",
        # CGNAT
        "http://100.64.0.1/internal",
        # Link-local & Cloud metadata
        "http://169.254.169.254/latest/meta-data/",
        "http://[fe80::1]/meta",
        # Multicast
        "http://224.0.0.1/stream",
        "http://[ff02::1]/stream",
        # Reserved & unspecified
        "http://0.0.0.0:8080/",
        "http://240.0.0.1/reserved",
        "http://[::]/unspecified",
        # IPv4-mapped IPv6
        "http://[::ffff:127.0.0.1]/admin",
        "http://[::ffff:10.0.0.1]/secret",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[::ffff:192.168.1.10]/internal",
        # Non-canonical numeric/hex/octal IP representations
        "http://2130706433/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        # Localhost/internal suffixes
        "http://db.internal/health",
        "http://redis.local/metrics",
    ]
    for url in forbidden_urls:
        with pytest.raises(SSRFProtectionError):
            validate_url_safety(url)


def test_ssrf_rejects_unsupported_schemes():
    invalid_schemes = [
        "file:///etc/passwd",
        "ftp://example.com/events.xml",
        "gopher://example.com/",
        "data:text/html,hello",
    ]
    for url in invalid_schemes:
        with pytest.raises(ValueError, match="Unsupported scheme"):
            validate_url_safety(url)


def test_ssrf_rejects_credentials_unapproved_ports_and_malformed_hostnames():
    with pytest.raises(SSRFProtectionError, match="Credentials"):
        validate_url_safety("https://user:pass@example.com/events")

    with pytest.raises(SSRFProtectionError, match="Credentials"):
        validate_url_safety("https://admin@example.com/events")

    for bad_port_url in [
        "http://93.184.216.34:22/",
        "https://93.184.216.34:6379/",
        "http://93.184.216.34:8080/",
        "https://93.184.216.34:8443/",
    ]:
        with pytest.raises(SSRFProtectionError, match="Port"):
            validate_url_safety(bad_port_url)

    for malformed in [
        "https://example.com./events",
        "https://bad..example.com/events",
        "https://bad host.com/events",
        "https://example.com/events\nX-Inject: 1",
    ]:
        with pytest.raises(ValueError):
            validate_url_safety(malformed)


def test_ssrf_blocks_dns_resolving_to_ipv4_mapped_or_mixed_ips():
    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"mixed.example": ["93.184.216.34", "10.0.0.5"]})):
        with pytest.raises(SSRFProtectionError):
            resolve_and_validate_url("https://mixed.example/events")

    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"mapped.example": ["::ffff:127.0.0.1"]})):
        with pytest.raises(SSRFProtectionError):
            resolve_and_validate_url("https://mapped.example/events")


@pytest.mark.anyio
async def test_redirects_to_blocked_destinations_are_rejected():
    visited_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        visited_urls.append(str(request.url))
        if request.url.host == "public.example":
            return httpx.Response(
                302,
                headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            )
        return httpx.Response(200, text="should never reach internal target")

    fetcher = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(handler))
    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"public.example": ["93.184.216.34"]})):
        with pytest.raises(SSRFProtectionError):
            await fetcher.fetch("https://public.example/events", check_robots=False, render_spa=False)

    assert visited_urls == ["https://public.example/events"]

    # Also verify redirect to unapproved port is blocked
    def handler_bad_port(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://public.example:8443/internal"})

    fetcher2 = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(handler_bad_port))
    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"public.example": ["93.184.216.34"]})):
        with pytest.raises(SSRFProtectionError, match="Port"):
            await fetcher2.fetch("https://public.example/events", check_robots=False, render_spa=False)


@pytest.mark.anyio
async def test_dns_rebinding_cannot_connect_to_unapproved_ip():
    """
    Simulates a DNS rebinding attack:
    - 1st DNS lookup (validation) returns public IP 93.184.216.34.
    - Any subsequent DNS lookup returns 127.0.0.1.
    Verifies PinnedIPNetworkBackend connects strictly to 93.184.216.34 without
    re-resolving DNS, and rejects direct unpinned rebinding attempts.
    """
    call_count = {"n": 0}
    connected_targets: list[tuple[str, int]] = []

    def rebinding_getaddrinfo(host, port, *args, **kwargs):
        call_count["n"] += 1
        ip = "93.184.216.34" if call_count["n"] == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port or 80))]

    class FakeByteStream(httpcore.AsyncNetworkStream):
        def __init__(self):
            self._sent = False

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK"

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            return None

        async def aclose(self) -> None:
            return None

        async def start_tls(self, *args, **kwargs):
            return self

        def get_extra_info(self, info: str):
            return None

    class RecordingInnerBackend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host: str, port: int, **kwargs) -> httpcore.AsyncNetworkStream:
            connected_targets.append((host, port))
            return FakeByteStream()

        async def connect_unix_socket(self, path: str, **kwargs):
            raise AssertionError("Unix sockets must never be called")

        async def sleep(self, seconds: float) -> None:
            return None

    fetcher = SafeFetcher(
        rate_limit_interval=0.0,
        network_backend_factory=lambda pinned: PinnedIPNetworkBackend(
            pinned_targets=pinned,
            inner=RecordingInnerBackend(),
        ),
    )

    with patch("socket.getaddrinfo", side_effect=rebinding_getaddrinfo):
        resp = await fetcher.fetch("http://rebind.example/events", check_robots=False, render_spa=False)

    assert resp.status_code == 200
    assert resp.text == "OK"
    # Connection went strictly to the pinned public IP, NEVER to rebind.example or 127.0.0.1
    assert connected_targets == [("93.184.216.34", 80)]
    assert call_count["n"] == 1

    # Also verify unpinned direct connect_tcp rejects a rebound private IP
    unpinned_backend = PinnedIPNetworkBackend(inner=RecordingInnerBackend())
    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"rebind.example": ["127.0.0.1"]})):
        with pytest.raises(SSRFProtectionError):
            await unpinned_backend.connect_tcp("rebind.example", 80)


@pytest.mark.anyio
async def test_playwright_subresource_requests_blocked_and_service_workers_disabled():
    fetcher = SafeFetcher(rate_limit_interval=0.0)

    for blocked_subresource in [
        "http://127.0.0.1/internal.js",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/api/secret",
        "http://[::ffff:127.0.0.1]/admin",
        "http://db.internal:5432/",
        "file:///etc/passwd",
    ]:
        route = SimpleNamespace(
            request=SimpleNamespace(url=blocked_subresource, method="GET", headers={}, post_data_buffer=None),
            abort=AsyncMock(),
            fulfill=AsyncMock(),
        )
        await fetcher.handle_playwright_route(route)
        route.abort.assert_awaited_once_with("accessdenied")
        route.fulfill.assert_not_called()

    # Public subresource is fulfilled via pinned outbound layer
    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "application/javascript"}, text="console.log(1);")

    fetcher_pub = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(ok_handler))
    pub_route = SimpleNamespace(
        request=SimpleNamespace(url="https://cdn.example.org/app.js", method="GET", headers={}, post_data_buffer=None),
        abort=AsyncMock(),
        fulfill=AsyncMock(),
    )
    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"cdn.example.org": ["93.184.216.34"]})):
        await fetcher_pub.handle_playwright_route(pub_route)
    pub_route.abort.assert_not_called()
    pub_route.fulfill.assert_awaited_once()

    # Verify render_with_playwright creates context with service_workers="block" and attaches route
    mock_page = MagicMock()
    mock_page.goto = AsyncMock()
    mock_page.wait_for_load_state = AsyncMock()
    mock_page.content = AsyncMock(return_value="<html><body>Rendered</body></html>")

    mock_context = MagicMock()
    mock_context.route = AsyncMock()
    mock_context.new_page = AsyncMock(return_value=mock_page)

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)
    mock_browser.close = AsyncMock()

    mock_pw_cm = MagicMock()
    mock_pw_instance = MagicMock()
    mock_pw_instance.chromium.launch = AsyncMock(return_value=mock_browser)
    mock_pw_cm.__aenter__ = AsyncMock(return_value=mock_pw_instance)
    mock_pw_cm.__aexit__ = AsyncMock(return_value=None)

    mock_pw_async_mod = SimpleNamespace(async_playwright=lambda: mock_pw_cm)
    mock_pw_pkg = SimpleNamespace(async_api=mock_pw_async_mod)

    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"spa.example.org": ["93.184.216.34"]})), \
         patch.dict("sys.modules", {"playwright": mock_pw_pkg, "playwright.async_api": mock_pw_async_mod}):
        html = await fetcher_pub.render_with_playwright("https://spa.example.org/events")

    assert html == "<html><body>Rendered</body></html>"
    mock_browser.new_context.assert_awaited_once()
    assert mock_browser.new_context.call_args.kwargs.get("service_workers") == "block"
    mock_context.route.assert_awaited_once()
    assert mock_context.route.call_args.args[0] == "**/*"


@pytest.mark.anyio
async def test_oversized_response_stopped_during_streaming():
    chunks_yielded = {"count": 0}

    class StreamingByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(20):
                chunks_yielded["count"] += 1
                yield b"A" * 100_000  # 100 KB per chunk; 2 MB total without Content-Length

    def stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=StreamingByteStream())

    fetcher = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(stream_handler))
    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"big.example.org": ["93.184.216.34"]})):
        with pytest.raises(ResponseSizeLimitError, match="streaming"):
            await fetcher.fetch(
                "https://big.example.org/huge.html",
                max_bytes=250_000,
                check_robots=False,
                render_spa=False,
            )

    # Stopped immediately after crossing 250_000 bytes (3 chunks = 300 KB), NOT reading all 20 chunks!
    assert chunks_yielded["count"] == 3


@pytest.mark.anyio
async def test_safe_public_http_and_https_pages_succeed():
    def public_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html><body><h1>Chennai Event</h1></body></html>")

    fetcher = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(public_handler))
    with patch("socket.getaddrinfo", side_effect=_fake_getaddrinfo({"events.example.org": ["93.184.216.34"]})):
        resp = await fetcher.fetch("https://events.example.org/upcoming", check_robots=True, render_spa=False)

    assert resp.status_code == 200
    assert "Chennai Event" in resp.text
