import asyncio
import ipaddress
import logging
import re
import socket
import urllib.parse
import urllib.robotparser
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Reserved and private IP networks to block for SSRF protection
BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),  # Multicast
    ipaddress.ip_network("240.0.0.0/4"),  # Reserved
    ipaddress.ip_network("255.255.255.255/32"),
    # IPv6 blocked
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),  # Unique local
    ipaddress.ip_network("fe80::/10"),  # Link-local
    ipaddress.ip_network("ff00::/8"),  # Multicast
]

DEFAULT_USER_AGENT = "TamilEventDiscoveryBot/1.0 (+https://github.com/karthi281104/Discovery_projects)"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB max response limit

SPA_SKELETON_PATTERNS = [
    re.compile(r'<div[^>]*id=["\']root["\'][^>]*>\s*</div>', re.IGNORECASE),
    re.compile(r'<div[^>]*id=["\']app["\'][^>]*>\s*</div>', re.IGNORECASE),
    re.compile(r'<div[^>]*id=["\']__next["\'][^>]*>\s*</div>', re.IGNORECASE),
    re.compile(r'<div[^>]*id=["\']root["\'][^>]*>\s*<!--.*?-->\s*</div>', re.IGNORECASE | re.DOTALL),
]


class SSRFProtectionError(Exception):
    """Raised when a URL resolves to a forbidden private, loopback, or reserved IP address."""
    pass


class ResponseSizeLimitError(Exception):
    """Raised when the fetched resource exceeds the allowed size limit."""
    pass


class RobotsDisallowedError(Exception):
    """Raised when access to a path is disallowed by the target host's robots.txt."""
    pass


class DomainRateLimiter:
    """Simple in-memory per-domain rate limiter."""

    def __init__(self, min_interval_seconds: float = 1.0):
        self.min_interval = min_interval_seconds
        self._last_request_time: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def wait_for_domain(self, domain: str) -> None:
        async with self._lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            last_time = self._last_request_time.get(domain, 0.0)
            elapsed = now - last_time
            if elapsed < self.min_interval:
                await asyncio.sleep(self.min_interval - elapsed)
            self._last_request_time[domain] = loop.time()


def validate_url_safety(url: str) -> str:
    """
    Validates that a URL uses http/https and resolves exclusively to public, routable IP addresses.
    Raises SSRFProtectionError or ValueError on unsafe targets.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported scheme '{parsed.scheme}': only http and https are permitted")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("URL must have a valid hostname")

    # Check for direct IP address literal in hostname
    try:
        ip = ipaddress.ip_address(hostname)
        for net in BLOCKED_NETWORKS:
            if ip in net:
                raise SSRFProtectionError(f"Target IP {ip} is in blocked network {net}")
        return url
    except ValueError:
        pass

    try:
        addr_info = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise SSRFProtectionError(f"DNS resolution failed for {hostname}: {exc}") from exc

    resolved_ips: list[str] = []
    for family, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        resolved_ips.append(ip_str)
        try:
            ip = ipaddress.ip_address(ip_str)
            for net in BLOCKED_NETWORKS:
                if ip in net:
                    raise SSRFProtectionError(
                        f"Resolved IP {ip} for host '{hostname}' is in blocked network {net}"
                    )
        except ValueError:
            continue

    if not resolved_ips:
        raise SSRFProtectionError(f"Host '{hostname}' resolved to no valid IP addresses")

    return url


def is_spa_skeleton(html_text: str | None) -> bool:
    """Detects if an HTML response contains an unrendered empty SPA skeleton."""
    if not html_text:
        return False
    for pattern in SPA_SKELETON_PATTERNS:
        if pattern.search(html_text):
            return True
    return False


class SafeFetcher:
    """
    HTTP client enforcing:
    - SSRF prevention (DNS validation on every hop and redirect destination)
    - Response size limit (5MB)
    - Per-domain rate limiting
    - Connection and read timeouts
    - Real robots.txt parsing and adherence
    - Dynamic client-side DOM rendering via Playwright for SPA skeletons
    - Custom User-Agent
    """

    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_seconds: float = 15.0,
        rate_limit_interval: float = 0.5,
    ):
        self.user_agent = user_agent
        self.timeout = httpx.Timeout(timeout_seconds, connect=10.0)
        self.rate_limiter = DomainRateLimiter(min_interval_seconds=rate_limit_interval)
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._robots_lock = asyncio.Lock()

    async def is_allowed_by_robots(self, url: str) -> bool:
        """
        Actually fetches and parses robots.txt for the host if not already cached.
        Respects disallowed paths and returns False if blocked.
        """
        parsed = urllib.parse.urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"

        async with self._robots_lock:
            if base not in self._robots_cache:
                robots_url = f"{base}/robots.txt"
                try:
                    validate_url_safety(robots_url)
                    resp = await self.fetch(robots_url, check_robots=False)
                    if resp.status_code == 200:
                        rp = urllib.robotparser.RobotFileParser()
                        rp.parse(resp.text.splitlines())
                        self._robots_cache[base] = rp
                    elif resp.status_code == 404:
                        rp = urllib.robotparser.RobotFileParser()
                        rp.parse([])
                        self._robots_cache[base] = rp
                    else:
                        self._robots_cache[base] = None
                except Exception as exc:
                    logger.debug("Could not fetch robots.txt for %s: %s", base, exc)
                    self._robots_cache[base] = None

        rp = self._robots_cache.get(base)
        if rp is not None:
            try:
                return rp.can_fetch(self.user_agent, url)
            except Exception:
                return True
        return True

    async def render_with_playwright(self, url: str) -> str:
        """
        Renders dynamic client-side DOM using Playwright headless Chromium.
        """
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.warning("Playwright is not installed in the current environment; skipping dynamic rendering")
            return ""

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                page = await browser.new_page(user_agent=self.user_agent)
                await page.goto(
                    url,
                    timeout=int(self.timeout.connect or 15.0) * 1000,
                    wait_until="domcontentloaded",
                )
                try:
                    await page.wait_for_load_state("networkidle", timeout=3000)
                except Exception:
                    pass
                content = await page.content()
                return content
            finally:
                await browser.close()

    async def fetch(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        max_redirects: int = 5,
        max_bytes: int = MAX_RESPONSE_BYTES,
        check_robots: bool = True,
        render_spa: bool = True,
    ) -> httpx.Response:
        """
        Fetches a URL with SSRF validation at every hop, redirect re-validation,
        robots.txt enforcement, response size limits, and optional Playwright SPA rendering.
        """
        current_url = url
        redirect_count = 0

        # Check robots.txt unless explicitly suppressed
        if check_robots:
            allowed = await self.is_allowed_by_robots(url)
            if not allowed:
                raise RobotsDisallowedError(f"URL '{url}' is disallowed by {self.user_agent} in robots.txt")

        merged_headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ta;q=0.8",
        }
        if headers:
            merged_headers.update(headers)

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
            while True:
                # 1. SSRF validation of current URL
                validate_url_safety(current_url)

                # 2. Rate limit per domain
                domain = urllib.parse.urlparse(current_url).netloc
                await self.rate_limiter.wait_for_domain(domain)

                # 3. Request without auto-following redirects so we can revalidate each destination
                response = await client.get(current_url, headers=merged_headers)

                # Check redirect
                if response.is_redirect:
                    redirect_count += 1
                    if redirect_count > max_redirects:
                        raise httpx.TooManyRedirects(f"Exceeded max redirects ({max_redirects})")

                    location = response.headers.get("location")
                    if not location:
                        return response
                    current_url = urllib.parse.urljoin(current_url, location)
                    continue

                # 4. Enforce max response size
                content_length = response.headers.get("content-length")
                if content_length:
                    try:
                        if int(content_length) > max_bytes:
                            raise ResponseSizeLimitError(
                                f"Response Content-Length {content_length} exceeds limit of {max_bytes} bytes"
                            )
                    except ValueError:
                        pass

                if len(response.content) > max_bytes:
                    raise ResponseSizeLimitError(
                        f"Response body {len(response.content)} exceeds limit of {max_bytes} bytes"
                    )

                response.raise_for_status()

                # 5. Check for empty SPA skeleton and dynamically render DOM via Playwright
                if render_spa and response.status_code == 200:
                    content_type = response.headers.get("content-type", "").lower()
                    if ("text/html" in content_type or "<html" in response.text[:200].lower()) and is_spa_skeleton(response.text):
                        logger.info("Empty SPA skeleton detected for %s; rendering dynamic DOM with Playwright", current_url)
                        try:
                            rendered_html = await self.render_with_playwright(current_url)
                            if rendered_html and not is_spa_skeleton(rendered_html):
                                return httpx.Response(
                                    status_code=response.status_code,
                                    headers=response.headers,
                                    text=rendered_html,
                                    request=response.request,
                                )
                        except Exception as exc:
                            logger.warning("Playwright rendering failed for %s: %s", current_url, exc)

                return response


async def fetch_url_content(url: str, **kwargs: Any) -> dict[str, Any]:
    """
    Fetches URL content safely using SafeFetcher and returns a structured dictionary:
    {"html": str, "status": int, "headers": dict}
    """
    fetcher = SafeFetcher()
    try:
        response = await fetcher.fetch(url, **kwargs)
        return {
            "html": response.text,
            "status": response.status_code,
            "headers": dict(response.headers),
        }
    except Exception as exc:
        return {
            "html": "",
            "status": 500,
            "headers": {},
            "error": str(exc),
        }

