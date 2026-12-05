import asyncio
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import ipaddress
import logging
import os
import re
import socket
import ssl
import tempfile
import time
import typing
import urllib.parse
import urllib.robotparser
from typing import Any, Callable, Literal

import httpcore
from httpcore._backends.anyio import AnyIOBackend
import httpx
from sqlalchemy import text

logger = logging.getLogger(__name__)

# Reserved and private IP networks to block for SSRF protection
BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local / Cloud metadata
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
    ipaddress.ip_network("::ffff:0:0/96"),  # IPv4-mapped IPv6 (also checked via ipv4_mapped)
    ipaddress.ip_network("fc00::/7"),  # Unique local
    ipaddress.ip_network("fe80::/10"),  # Link-local
    ipaddress.ip_network("ff00::/8"),  # Multicast
]

ALLOWED_SCHEMES = frozenset({"http", "https"})
DEFAULT_ALLOWED_PORTS = frozenset({80, 443})
BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.aws.internal",
})
BLOCKED_HOSTNAME_SUFFIXES = (".localhost", ".local", ".internal")

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.IGNORECASE)
_NUMERIC_OR_HEX_IP_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|\d+)$", re.IGNORECASE)
_ROBOTS_FIELD_RE = re.compile(r"^[a-z0-9_-]+$", re.IGNORECASE)
_HTML_SNIFF_RE = re.compile(r"<\s*(?:!doctype|html|head|body|script|title)\b", re.IGNORECASE)

DEFAULT_USER_AGENT = "TamilEventDiscoveryBot/1.0 (+https://github.com/karthi281104/Discovery_projects)"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB max response limit
DEFAULT_ROBOTS_CACHE_TTL_SECONDS = 3600.0
DEFAULT_ROBOTS_ERROR_TTL_SECONDS = 60.0
DEFAULT_ROBOTS_MAX_CACHE_ENTRIES = 1024

SPA_SKELETON_PATTERNS = [
    re.compile(r'<div[^>]*id=["\']root["\'][^>]*>\s*</div>', re.IGNORECASE),
    re.compile(r'<div[^>]*id=["\']app["\'][^>]*>\s*</div>', re.IGNORECASE),
    re.compile(r'<div[^>]*id=["\']__next["\'][^>]*>\s*</div>', re.IGNORECASE),
    re.compile(r'<div[^>]*id=["\']root["\'][^>]*>\s*<!--.*?-->\s*</div>', re.IGNORECASE | re.DOTALL),
]

RobotsStatus = Literal["robots_allowed", "robots_disallowed", "robots_unknown"]


class SSRFProtectionError(Exception):
    """Raised when a URL resolves to a forbidden private, loopback, or reserved destination."""
    pass


class ResponseSizeLimitError(Exception):
    """Raised when the fetched resource exceeds the allowed size limit."""
    pass


class RobotsDisallowedError(Exception):
    """Raised when crawling is blocked by robots.txt policy or retrieval failure."""

    def __init__(self, message: str, *, decision: "RobotsPolicy | None" = None):
        super().__init__(message)
        self.decision = decision


@dataclass(frozen=True)
class RobotsPolicy:
    """Evaluated robots.txt policy decision with reason, TTL, and optional Crawl-delay."""
    status: RobotsStatus
    reason: str
    base_url: str
    status_code: int | None = None
    crawl_delay: float | None = None
    fetched_at: float = 0.0
    expires_at: float = 0.0
    parser: urllib.robotparser.RobotFileParser | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "robots_decision": self.status,
            "robots_reason": self.reason,
            "robots_status_code": self.status_code,
            "robots_crawl_delay": self.crawl_delay,
        }


@dataclass(frozen=True)
class ValidatedTarget:
    """Validated outbound request target with pinned public IP address."""
    url: str
    scheme: str
    hostname: str
    port: int
    pinned_ip: str
    resolved_ips: tuple[str, ...]


@contextmanager
def _interprocess_file_lock(lock_path: str):
    """Cross-platform advisory/exclusive file lock for cross-process coordination."""
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "a+b") as fh:
        if os.name == "nt":
            import msvcrt
            # Ensure at least 1 byte exists to lock on Windows
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\x00")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.01)
            try:
                yield fh
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield fh
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class DomainRateLimiter:
    """
    Cross-process per-domain rate limiter.

    Uses atomic slot reservation in a shared database table (`domain_rate_limits`)
    when available, falling back to an OS file-locked shared state directory so
    rate limits hold across separate Python worker processes and containers.
    """

    def __init__(
        self,
        min_interval_seconds: float = 1.0,
        *,
        db_engine: Any | None = None,
        state_dir: str | None = None,
        use_shared_store: bool = True,
    ):
        self.min_interval = min_interval_seconds
        self._db_engine = db_engine
        self._state_dir = state_dir or os.path.join(tempfile.gettempdir(), "tamil_event_discovery_ratelimits")
        self._use_shared_store = use_shared_store
        self._last_request_time: dict[str, float] = {}
        self._lock = asyncio.Lock()

    def _get_engine(self) -> Any | None:
        if self._db_engine is not None:
            return self._db_engine
        if not self._use_shared_store:
            return None
        try:
            from app.db.session import engine as app_engine
            return app_engine
        except Exception:
            return None

    def _reserve_via_db(self, engine: Any, domain: str, interval: float) -> float | None:
        """Atomically reserves the next request slot in `domain_rate_limits`. Returns wait seconds or None if unavailable."""
        now_epoch = time.time()
        dialect = getattr(getattr(engine, "dialect", None), "name", "")
        try:
            with engine.connect() as conn:
                if dialect == "sqlite":
                    conn.execute(text("BEGIN IMMEDIATE"))
                    row = conn.execute(
                        text("SELECT next_allowed_at FROM domain_rate_limits WHERE domain = :domain"),
                        {"domain": domain},
                    ).fetchone()
                    existing_next = float(row[0]) if row and row[0] is not None else 0.0
                    wait_seconds = max(0.0, existing_next - now_epoch)
                    new_next = max(now_epoch, existing_next) + interval
                    conn.execute(
                        text(
                            "INSERT INTO domain_rate_limits (domain, next_allowed_at, crawl_delay, updated_at) "
                            "VALUES (:domain, :next_allowed_at, :crawl_delay, CURRENT_TIMESTAMP) "
                            "ON CONFLICT(domain) DO UPDATE SET "
                            "next_allowed_at = excluded.next_allowed_at, "
                            "crawl_delay = excluded.crawl_delay, "
                            "updated_at = CURRENT_TIMESTAMP"
                        ),
                        {"domain": domain, "next_allowed_at": new_next, "crawl_delay": interval},
                    )
                    conn.commit()
                    return wait_seconds

                if dialect == "postgresql":
                    with conn.begin():
                        conn.execute(
                            text(
                                "INSERT INTO domain_rate_limits (domain, next_allowed_at, crawl_delay) "
                                "VALUES (:domain, 0.0, :crawl_delay) ON CONFLICT (domain) DO NOTHING"
                            ),
                            {"domain": domain, "crawl_delay": interval},
                        )
                        row = conn.execute(
                            text("SELECT next_allowed_at FROM domain_rate_limits WHERE domain = :domain FOR UPDATE"),
                            {"domain": domain},
                        ).fetchone()
                        existing_next = float(row[0]) if row and row[0] is not None else 0.0
                        wait_seconds = max(0.0, existing_next - now_epoch)
                        new_next = max(now_epoch, existing_next) + interval
                        conn.execute(
                            text(
                                "UPDATE domain_rate_limits "
                                "SET next_allowed_at = :next_allowed_at, crawl_delay = :crawl_delay, updated_at = NOW() "
                                "WHERE domain = :domain"
                            ),
                            {"domain": domain, "next_allowed_at": new_next, "crawl_delay": interval},
                        )
                    return wait_seconds
        except Exception as exc:
            logger.debug("DB rate-limit store unavailable for %s (%s); falling back to file lock", domain, exc)
        return None

    def _reserve_via_file(self, domain: str, interval: float) -> float:
        """Atomically reserves the next request slot using an OS file lock."""
        domain_hash = hashlib.sha256(domain.encode("utf-8")).hexdigest()[:32]
        lock_path = os.path.join(self._state_dir, f"{domain_hash}.lock")
        slot_path = os.path.join(self._state_dir, f"{domain_hash}.slot")

        with _interprocess_file_lock(lock_path):
            now_epoch = time.time()
            existing_next = 0.0
            if os.path.exists(slot_path):
                try:
                    with open(slot_path, "r", encoding="utf-8") as sf:
                        raw = sf.read().strip()
                        if raw:
                            existing_next = float(raw)
                except (OSError, ValueError):
                    existing_next = 0.0

            wait_seconds = max(0.0, existing_next - now_epoch)
            new_next = max(now_epoch, existing_next) + interval
            with open(slot_path, "w", encoding="utf-8") as sf:
                sf.write(f"{new_next:.6f}")
                sf.flush()
            return wait_seconds

    def _reserve_slot_sync(self, domain: str, interval: float) -> float:
        engine = self._get_engine()
        if engine is not None:
            waited = self._reserve_via_db(engine, domain, interval)
            if waited is not None:
                return waited
        return self._reserve_via_file(domain, interval)

    async def wait_for_domain(self, domain: str, *, min_interval_override: float | None = None) -> None:
        effective_interval = max(self.min_interval, float(min_interval_override or 0.0))
        if effective_interval <= 0.0:
            return

        clean_domain = (domain or "").strip().lower()
        if not clean_domain:
            return

        async with self._lock:
            if self._use_shared_store:
                wait_seconds = await asyncio.to_thread(self._reserve_slot_sync, clean_domain, effective_interval)
                if wait_seconds > 0.0:
                    await asyncio.sleep(wait_seconds)
                self._last_request_time[clean_domain] = time.monotonic()
            else:
                now = time.monotonic()
                last_time = self._last_request_time.get(clean_domain, 0.0)
                elapsed = now - last_time
                if elapsed < effective_interval:
                    await asyncio.sleep(effective_interval - elapsed)
                self._last_request_time[clean_domain] = time.monotonic()


def _assert_public_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    context: str,
) -> None:
    """
    Verifies that an IP address (and any embedded IPv4 address in IPv6 transition schemes)
    is strictly a globally routable public address. Raises SSRFProtectionError otherwise.
    """
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            _assert_public_ip(ip_obj.ipv4_mapped, f"{context} (IPv4-mapped {ip_obj})")
        if ip_obj.sixtofour is not None:
            _assert_public_ip(ip_obj.sixtofour, f"{context} (6to4 {ip_obj})")
        if ip_obj.teredo is not None:
            _assert_public_ip(ip_obj.teredo.server, f"{context} (Teredo server {ip_obj})")
            _assert_public_ip(ip_obj.teredo.client, f"{context} (Teredo client {ip_obj})")

    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    ):
        raise SSRFProtectionError(f"{context}: IP address {ip_obj} is private, special-use, or non-global")

    for net in BLOCKED_NETWORKS:
        if ip_obj in net:
            raise SSRFProtectionError(f"{context}: IP address {ip_obj} is in blocked network {net}")


def _try_parse_ip_literal(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parses canonical IPv4 or IPv6 literals (rejecting zone IDs)."""
    clean = hostname.strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    if "%" in clean:
        raise SSRFProtectionError(f"IPv6 zone identifiers are not permitted in URL hostname '{hostname}'")
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        return None


def _validate_hostname_syntax(hostname: str) -> tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    """
    Validates hostname syntax strictly:
    - Rejects control chars, whitespace, credentials markers, backslashes, empty/oversized labels.
    - Rejects ambiguous octal/hex/integer IPv4 notations (e.g. 0x7f000001, 2130706433, 0177.0.0.1).
    - Rejects reserved local hostnames (localhost, *.local, *.internal).
    Returns (normalized_ascii_hostname, ip_obj_if_literal).
    """
    if not hostname or any(ord(c) <= 32 or ord(c) == 127 for c in hostname):
        raise ValueError("URL hostname is empty or contains invalid whitespace/control characters")
    if any(ch in hostname for ch in ("@", "\\", "/", "?", "#", "%")):
        raise ValueError(f"Malformed hostname '{hostname}'")

    ip_literal = _try_parse_ip_literal(hostname)
    if ip_literal is not None:
        return str(ip_literal), ip_literal

    parts = hostname.split(".")
    if all(_NUMERIC_OR_HEX_IP_RE.match(p) for p in parts):
        raise SSRFProtectionError(f"Non-canonical numeric/hex/octal IP hostname '{hostname}' is not permitted")

    if hostname.startswith(".") or hostname.endswith(".") or ".." in hostname:
        raise ValueError(f"Malformed hostname '{hostname}'")

    try:
        ascii_host = hostname.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError(f"Invalid IDNA hostname '{hostname}': {exc}") from exc

    if len(ascii_host) > 253:
        raise ValueError(f"Hostname '{ascii_host}' exceeds 253 characters")

    if ascii_host in BLOCKED_HOSTNAMES or ascii_host.endswith(BLOCKED_HOSTNAME_SUFFIXES):
        raise SSRFProtectionError(f"Internal/local hostname '{ascii_host}' is blocked")

    labels = ascii_host.split(".")
    for label in labels:
        if not label or len(label) > 63 or not _HOSTNAME_LABEL_RE.match(label):
            raise ValueError(f"Malformed hostname label '{label}' in '{hostname}'")

    return ascii_host, None


def resolve_and_validate_url(
    url: str,
    *,
    allowed_ports: frozenset[int] = DEFAULT_ALLOWED_PORTS,
) -> ValidatedTarget:
    """
    Strictly validates URL scheme, credentials, hostname syntax, port, and DNS resolution.
    Returns a ValidatedTarget containing a verified public pinned IP address.
    Raises ValueError on malformed URL/unsupported scheme and SSRFProtectionError on blocked targets.
    """
    if not isinstance(url, str) or not url:
        raise ValueError("URL must be a non-empty string")
    if any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("URL contains control characters")
    if url != url.strip() or any(c.isspace() for c in url):
        raise ValueError("URL contains invalid whitespace")

    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise ValueError(f"Unsupported scheme '{parsed.scheme}': only http and https are permitted")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SSRFProtectionError("Credentials in URLs are not permitted")

    if not parsed.netloc or not parsed.hostname:
        raise ValueError("URL must have a valid hostname")

    raw_port = parsed.port
    effective_port = raw_port if raw_port is not None else (443 if scheme == "https" else 80)

    ascii_host, ip_literal = _validate_hostname_syntax(parsed.hostname)

    if effective_port not in allowed_ports:
        raise SSRFProtectionError(
            f"Port {effective_port} is not permitted; only ports {sorted(allowed_ports)} are allowed"
        )

    if ip_literal is not None:
        _assert_public_ip(ip_literal, f"Target '{ascii_host}'")
        ip_str = str(ip_literal)
        return ValidatedTarget(
            url=url,
            scheme=scheme,
            hostname=ascii_host,
            port=effective_port,
            pinned_ip=ip_str,
            resolved_ips=(ip_str,),
        )

    try:
        addr_info = socket.getaddrinfo(ascii_host, effective_port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SSRFProtectionError(f"DNS resolution failed for {ascii_host}: {exc}") from exc

    validated_ips: list[str] = []
    for _, _, _, _, sockaddr in addr_info:
        ip_raw = sockaddr[0]
        ip_clean = ip_raw.split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(ip_clean)
        except ValueError:
            continue
        _assert_public_ip(ip_obj, f"Resolved IP for host '{ascii_host}'")
        ip_norm = str(ip_obj)
        if ip_norm not in validated_ips:
            validated_ips.append(ip_norm)

    if not validated_ips:
        raise SSRFProtectionError(f"Host '{ascii_host}' resolved to no valid public IP addresses")

    return ValidatedTarget(
        url=url,
        scheme=scheme,
        hostname=ascii_host,
        port=effective_port,
        pinned_ip=validated_ips[0],
        resolved_ips=tuple(validated_ips),
    )


def validate_url_safety(
    url: str,
    *,
    allowed_ports: frozenset[int] = DEFAULT_ALLOWED_PORTS,
) -> str:
    """
    Validates that a URL uses http/https, approved ports, no credentials, valid hostname,
    and resolves exclusively to public, routable IP addresses.
    Raises SSRFProtectionError or ValueError on unsafe targets.
    """
    resolve_and_validate_url(url, allowed_ports=allowed_ports)
    return url


def _canonical_base_url(target: ValidatedTarget) -> str:
    port_part = f":{target.port}" if (
        (target.scheme == "http" and target.port != 80)
        or (target.scheme == "https" and target.port != 443)
    ) else ""
    host_part = f"[{target.hostname}]" if ":" in target.hostname else target.hostname
    return f"{target.scheme}://{host_part}{port_part}"


def _parse_robots_body(
    raw_bytes: bytes,
    robots_url: str,
) -> tuple[bool, urllib.robotparser.RobotFileParser | None, str]:
    """
    Validates and parses a robots.txt payload strictly.
    Rejects binary payloads, invalid UTF-8, HTML pages returned with 200 OK,
    and non-directive garbage so malformed responses fail closed (`robots_unknown`).
    """
    if b"\x00" in raw_bytes:
        return False, None, "Malformed robots.txt: binary null bytes detected"

    try:
        decoded = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False, None, "Malformed robots.txt: invalid UTF-8 encoding"

    if _HTML_SNIFF_RE.search(decoded):
        return False, None, "Malformed robots.txt: HTML document returned instead of robots directives"

    lines = decoded.splitlines()
    saw_user_agent = False
    saw_rule_directive = False
    directive_count = 0

    for raw_line in lines:
        stripped = raw_line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if ":" not in stripped:
            return False, None, f"Malformed robots.txt: invalid directive line '{stripped[:60]}'"
        field_name, _, _ = stripped.partition(":")
        key = field_name.strip().lower()
        if not _ROBOTS_FIELD_RE.match(key):
            return False, None, f"Malformed robots.txt: invalid field name '{key[:40]}'"
        directive_count += 1
        if key == "user-agent":
            saw_user_agent = True
        elif key in ("allow", "disallow", "crawl-delay", "noindex"):
            saw_rule_directive = True

    if saw_rule_directive and not saw_user_agent:
        return False, None, "Malformed robots.txt: rule directives found without a User-agent group"

    rp = urllib.robotparser.RobotFileParser()
    rp.set_url(robots_url)
    rp.parse(lines)
    if directive_count == 0:
        return True, rp, "Empty robots.txt (HTTP 200; no crawl restrictions)"
    return True, rp, "Valid robots.txt parsed (HTTP 200)"


def _parse_retry_after(header_val: str | None, default_seconds: float) -> float:
    if not header_val:
        return default_seconds
    try:
        seconds = float(header_val.strip())
        return max(1.0, min(seconds, 3600.0))
    except (ValueError, TypeError):
        return default_seconds


def is_spa_skeleton(html_text: str | None) -> bool:
    """Detects if an HTML response contains an unrendered empty SPA skeleton."""
    if not html_text:
        return False
    for pattern in SPA_SKELETON_PATTERNS:
        if pattern.search(html_text):
            return True
    return False


class PinnedIPNetworkBackend(httpcore.AsyncNetworkBackend):
    """
    httpcore network backend that pins outbound TCP connections to pre-validated public IP
    addresses, preventing DNS rebinding between URL validation and socket connection.
    """

    def __init__(
        self,
        pinned_targets: dict[tuple[str, int], str] | None = None,
        *,
        allowed_ports: frozenset[int] = DEFAULT_ALLOWED_PORTS,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ):
        self.pinned_targets: dict[tuple[str, int], str] = pinned_targets if pinned_targets is not None else {}
        self.allowed_ports = allowed_ports
        self._inner = inner or AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: typing.Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if port not in self.allowed_ports:
            raise SSRFProtectionError(f"Connection to unapproved port {port} blocked")

        clean_host = host.strip().lower()
        if clean_host.startswith("[") and clean_host.endswith("]"):
            clean_host = clean_host[1:-1]

        pinned_ip = self.pinned_targets.get((clean_host, port))
        if pinned_ip is not None:
            ip_obj = ipaddress.ip_address(pinned_ip)
            _assert_public_ip(ip_obj, f"Pinned IP for '{clean_host}'")
            connect_host = pinned_ip
        else:
            ip_literal = _try_parse_ip_literal(clean_host)
            if ip_literal is not None:
                _assert_public_ip(ip_literal, f"Direct IP '{clean_host}'")
                connect_host = str(ip_literal)
            else:
                scheme = "https" if port == 443 else "http"
                target = resolve_and_validate_url(
                    f"{scheme}://{clean_host}:{port}",
                    allowed_ports=self.allowed_ports,
                )
                connect_host = target.pinned_ip
                self.pinned_targets[(clean_host, port)] = connect_host

        return await self._inner.connect_tcp(
            host=connect_host,
            port=port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: typing.Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SSRFProtectionError("Unix domain socket connections are forbidden")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class PinnedHTTPTransport(httpx.AsyncHTTPTransport):
    """
    httpx AsyncHTTPTransport wired with PinnedIPNetworkBackend, trust_env=False,
    and disabled keep-alive connection reuse across re-validated hops.
    """

    def __init__(
        self,
        pinned_targets: dict[tuple[str, int], str] | None = None,
        *,
        allowed_ports: frozenset[int] = DEFAULT_ALLOWED_PORTS,
        verify: ssl.SSLContext | str | bool = True,
        network_backend: PinnedIPNetworkBackend | None = None,
    ) -> None:
        super().__init__(
            verify=verify,
            trust_env=False,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=0),
        )
        self.network_backend = network_backend or PinnedIPNetworkBackend(
            pinned_targets=pinned_targets,
            allowed_ports=allowed_ports,
        )
        ssl_context = httpx.create_ssl_context(verify=verify, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=20,
            max_keepalive_connections=0,
            network_backend=self.network_backend,
        )


class SafeFetcher:
    """
    Hardened outbound HTTP client enforcing:
    - Strict URL validation (HTTP/HTTPS only, approved ports, no credentials, valid hostnames)
    - Connection-level DNS pinning (prevents DNS rebinding between check and connect)
    - Manual per-hop redirect validation and re-pinning
    - Streaming body consumption with hard byte cutoff (never buffers unbounded responses)
    - Cross-process per-domain rate limiting (DB or file-lock backed) + Crawl-delay honoring
    - Fail-closed RFC 9309 robots.txt enforcement (robots_allowed / robots_disallowed / robots_unknown)
      with bounded TTL caching and invalidation
    - Hardened Playwright SPA rendering (service workers blocked, every request/subresource validated & pinned)
    """

    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_seconds: float = 15.0,
        rate_limit_interval: float = 0.5,
        allowed_ports: frozenset[int] = DEFAULT_ALLOWED_PORTS,
        transport: httpx.AsyncBaseTransport | None = None,
        network_backend_factory: Callable[[dict[tuple[str, int], str]], PinnedIPNetworkBackend] | None = None,
        robots_cache_ttl: float = DEFAULT_ROBOTS_CACHE_TTL_SECONDS,
        robots_error_ttl: float = DEFAULT_ROBOTS_ERROR_TTL_SECONDS,
        robots_max_cache_entries: int = DEFAULT_ROBOTS_MAX_CACHE_ENTRIES,
        rate_limit_db_engine: Any | None = None,
        rate_limit_state_dir: str | None = None,
        use_shared_rate_limit: bool = True,
    ):
        self.user_agent = user_agent
        self.timeout = httpx.Timeout(timeout_seconds, connect=10.0)
        self.rate_limiter = DomainRateLimiter(
            min_interval_seconds=rate_limit_interval,
            db_engine=rate_limit_db_engine,
            state_dir=rate_limit_state_dir,
            use_shared_store=use_shared_rate_limit,
        )
        self.allowed_ports = allowed_ports
        self._custom_transport = transport
        self._network_backend_factory = network_backend_factory
        self.robots_cache_ttl = robots_cache_ttl
        self.robots_error_ttl = robots_error_ttl
        self.robots_max_cache_entries = max(1, robots_max_cache_entries)
        self._robots_cache: OrderedDict[str, RobotsPolicy] = OrderedDict()
        self._robots_decisions: dict[str, RobotsPolicy] = {}
        self.last_robots_decision: RobotsPolicy | None = None
        self._robots_lock = asyncio.Lock()

    def _create_transport(self, pinned_targets: dict[tuple[str, int], str]) -> httpx.AsyncBaseTransport:
        if self._custom_transport is not None:
            return self._custom_transport
        backend = (
            self._network_backend_factory(pinned_targets)
            if self._network_backend_factory is not None
            else PinnedIPNetworkBackend(pinned_targets=pinned_targets, allowed_ports=self.allowed_ports)
        )
        return PinnedHTTPTransport(
            pinned_targets=pinned_targets,
            allowed_ports=self.allowed_ports,
            network_backend=backend,
        )

    def _store_robots_cache(self, base: str, policy: RobotsPolicy) -> None:
        if base in self._robots_cache:
            self._robots_cache.move_to_end(base)
        self._robots_cache[base] = policy
        while len(self._robots_cache) > self.robots_max_cache_entries:
            self._robots_cache.popitem(last=False)

    def invalidate_robots_cache(self, url_or_base: str | None = None) -> None:
        """Invalidates cached robots.txt policy for a specific URL/base or for all hosts."""
        if url_or_base is None:
            self._robots_cache.clear()
            return
        try:
            parsed = urllib.parse.urlsplit(url_or_base)
            if parsed.scheme and parsed.hostname:
                port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
                port_part = f":{port}" if (
                    (parsed.scheme.lower() == "http" and port != 80)
                    or (parsed.scheme.lower() == "https" and port != 443)
                ) else ""
                host_part = f"[{parsed.hostname.lower()}]" if ":" in parsed.hostname else parsed.hostname.lower()
                base = f"{parsed.scheme.lower()}://{host_part}{port_part}"
                self._robots_cache.pop(base, None)
                return
        except Exception:
            pass
        self._robots_cache.pop(url_or_base.rstrip("/"), None)

    def get_robots_decision(self, url: str) -> RobotsPolicy | None:
        """Returns the most recent evaluated RobotsPolicy for a URL's origin, if any."""
        try:
            parsed = urllib.parse.urlsplit(url)
            if parsed.scheme and parsed.hostname:
                port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
                port_part = f":{port}" if (
                    (parsed.scheme.lower() == "http" and port != 80)
                    or (parsed.scheme.lower() == "https" and port != 443)
                ) else ""
                host_part = f"[{parsed.hostname.lower()}]" if ":" in parsed.hostname else parsed.hostname.lower()
                base = f"{parsed.scheme.lower()}://{host_part}{port_part}"
                if base in self._robots_decisions:
                    return self._robots_decisions[base]
        except Exception:
            pass
        return self.last_robots_decision

    def _record_decision(self, base: str, decision: RobotsPolicy) -> RobotsPolicy:
        self._robots_decisions[base] = decision
        self.last_robots_decision = decision
        return decision

    async def evaluate_robots_policy(self, url: str, *, force_refresh: bool = False) -> RobotsPolicy:
        """
        Evaluates robots.txt policy for `url` and returns a RobotsPolicy with status
        `robots_allowed`, `robots_disallowed`, or `robots_unknown` and an explicit reason.

        - 200 (valid): allows or disallows per directives (honoring Crawl-delay).
        - 200 (malformed): `robots_unknown` (fail-closed -> blocks crawling).
        - 404 / 410: `robots_allowed` (no crawl restrictions per RFC 9309).
        - 401 / 403: `robots_disallowed` (fail-closed -> blocks crawling).
        - 429 / 5xx / network error / timeout: `robots_unknown` (fail-closed -> blocks crawling until retry succeeds).
        """
        target = resolve_and_validate_url(url, allowed_ports=self.allowed_ports)
        base = _canonical_base_url(target)

        async with self._robots_lock:
            now_mono = time.monotonic()
            if not force_refresh and base in self._robots_cache:
                cached = self._robots_cache[base]
                if now_mono < cached.expires_at:
                    self._robots_cache.move_to_end(base)
                    if cached.status == "robots_allowed" and cached.parser is not None:
                        try:
                            can_fetch = cached.parser.can_fetch(self.user_agent, url)
                        except Exception:
                            return self._record_decision(
                                base,
                                RobotsPolicy(
                                    status="robots_unknown",
                                    reason="Failed evaluating cached robots.txt rules",
                                    base_url=base,
                                    status_code=cached.status_code,
                                    crawl_delay=cached.crawl_delay,
                                    fetched_at=cached.fetched_at,
                                    expires_at=cached.expires_at,
                                ),
                            )
                        if can_fetch:
                            return self._record_decision(
                                base,
                                RobotsPolicy(
                                    status="robots_allowed",
                                    reason=f"Allowed by cached robots.txt ({cached.reason})",
                                    base_url=base,
                                    status_code=cached.status_code,
                                    crawl_delay=cached.crawl_delay,
                                    fetched_at=cached.fetched_at,
                                    expires_at=cached.expires_at,
                                    parser=cached.parser,
                                ),
                            )
                        return self._record_decision(
                            base,
                            RobotsPolicy(
                                status="robots_disallowed",
                                reason=f"Disallowed by cached robots.txt rule for {self.user_agent}",
                                base_url=base,
                                status_code=cached.status_code,
                                crawl_delay=cached.crawl_delay,
                                fetched_at=cached.fetched_at,
                                expires_at=cached.expires_at,
                                parser=cached.parser,
                            ),
                        )
                    return self._record_decision(base, cached)
                # Expired cache entry -> remove and re-fetch
                self._robots_cache.pop(base, None)

            robots_url = f"{base}/robots.txt"
            try:
                resp = await self._send_pinned_request(
                    "GET",
                    robots_url,
                    max_redirects=5,
                    max_bytes=512 * 1024,
                    raise_for_status=False,
                )
            except (SSRFProtectionError, ValueError):
                raise
            except (httpx.TimeoutException, httpx.RequestError, ResponseSizeLimitError) as exc:
                fetched_at = time.monotonic()
                unknown_policy = RobotsPolicy(
                    status="robots_unknown",
                    reason=f"robots.txt retrieval failed ({type(exc).__name__}: {exc}); crawling blocked until retry",
                    base_url=base,
                    status_code=None,
                    fetched_at=fetched_at,
                    expires_at=fetched_at + self.robots_error_ttl,
                )
                self._store_robots_cache(base, unknown_policy)
                return self._record_decision(base, unknown_policy)
            except Exception as exc:
                fetched_at = time.monotonic()
                unknown_policy = RobotsPolicy(
                    status="robots_unknown",
                    reason=f"Unexpected robots.txt error ({type(exc).__name__}: {exc}); crawling blocked until retry",
                    base_url=base,
                    status_code=None,
                    fetched_at=fetched_at,
                    expires_at=fetched_at + self.robots_error_ttl,
                )
                self._store_robots_cache(base, unknown_policy)
                return self._record_decision(base, unknown_policy)

            fetched_at = time.monotonic()
            code = resp.status_code

            if code == 200:
                is_valid, parser, parse_reason = _parse_robots_body(resp.content, robots_url)
                if not is_valid or parser is None:
                    malformed_policy = RobotsPolicy(
                        status="robots_unknown",
                        reason=parse_reason,
                        base_url=base,
                        status_code=code,
                        fetched_at=fetched_at,
                        expires_at=fetched_at + self.robots_error_ttl,
                    )
                    self._store_robots_cache(base, malformed_policy)
                    return self._record_decision(base, malformed_policy)

                crawl_delay_val: float | None = None
                try:
                    raw_delay = parser.crawl_delay(self.user_agent)
                    if raw_delay is not None:
                        crawl_delay_val = max(0.0, min(float(raw_delay), 60.0))
                except Exception:
                    crawl_delay_val = None

                base_policy = RobotsPolicy(
                    status="robots_allowed",
                    reason=parse_reason,
                    base_url=base,
                    status_code=code,
                    crawl_delay=crawl_delay_val,
                    fetched_at=fetched_at,
                    expires_at=fetched_at + self.robots_cache_ttl,
                    parser=parser,
                )
                self._store_robots_cache(base, base_policy)

                try:
                    can_fetch = parser.can_fetch(self.user_agent, url)
                except Exception as exc:
                    err_policy = RobotsPolicy(
                        status="robots_unknown",
                        reason=f"Failed evaluating robots.txt rules: {exc}",
                        base_url=base,
                        status_code=code,
                        fetched_at=fetched_at,
                        expires_at=fetched_at + self.robots_error_ttl,
                    )
                    return self._record_decision(base, err_policy)

                if can_fetch:
                    return self._record_decision(base, base_policy)
                disallowed_decision = RobotsPolicy(
                    status="robots_disallowed",
                    reason=f"Disallowed by robots.txt (HTTP 200) for {self.user_agent}",
                    base_url=base,
                    status_code=code,
                    crawl_delay=crawl_delay_val,
                    fetched_at=fetched_at,
                    expires_at=fetched_at + self.robots_cache_ttl,
                    parser=parser,
                )
                return self._record_decision(base, disallowed_decision)

            if code in (404, 410):
                absent_policy = RobotsPolicy(
                    status="robots_allowed",
                    reason=f"robots.txt returned HTTP {code} (no crawl restrictions per RFC 9309)",
                    base_url=base,
                    status_code=code,
                    fetched_at=fetched_at,
                    expires_at=fetched_at + self.robots_cache_ttl,
                )
                self._store_robots_cache(base, absent_policy)
                return self._record_decision(base, absent_policy)

            if code in (401, 403):
                forbidden_policy = RobotsPolicy(
                    status="robots_disallowed",
                    reason=f"robots.txt returned HTTP {code} Forbidden (fail-closed crawl block)",
                    base_url=base,
                    status_code=code,
                    fetched_at=fetched_at,
                    expires_at=fetched_at + self.robots_error_ttl,
                )
                self._store_robots_cache(base, forbidden_policy)
                return self._record_decision(base, forbidden_policy)

            if code == 429:
                ttl = _parse_retry_after(resp.headers.get("retry-after"), self.robots_error_ttl)
                rate_limited_policy = RobotsPolicy(
                    status="robots_unknown",
                    reason="robots.txt returned HTTP 429 Too Many Requests; crawling blocked until retry",
                    base_url=base,
                    status_code=code,
                    fetched_at=fetched_at,
                    expires_at=fetched_at + ttl,
                )
                self._store_robots_cache(base, rate_limited_policy)
                return self._record_decision(base, rate_limited_policy)

            # 5xx or any unexpected non-200/404 status -> fail-closed robots_unknown
            err_policy = RobotsPolicy(
                status="robots_unknown",
                reason=f"robots.txt returned HTTP {code}; crawling blocked until successful retry",
                base_url=base,
                status_code=code,
                fetched_at=fetched_at,
                expires_at=fetched_at + self.robots_error_ttl,
            )
            self._store_robots_cache(base, err_policy)
            return self._record_decision(base, err_policy)

    async def is_allowed_by_robots(self, url: str) -> bool:
        """
        Evaluates robots.txt policy and returns True ONLY when policy is `robots_allowed`.
        Both `robots_disallowed` and `robots_unknown` return False (fail-closed).
        """
        decision = await self.evaluate_robots_policy(url)
        return decision.status == "robots_allowed"

    async def _send_pinned_request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        max_redirects: int = 5,
        max_bytes: int = MAX_RESPONSE_BYTES,
        raise_for_status: bool = True,
        min_interval_override: float | None = None,
    ) -> httpx.Response:
        """
        Executes an HTTP/HTTPS request with per-hop URL/DNS validation, connection-level IP pinning,
        manual redirect checking, cross-process domain rate limiting, and streaming byte-limit enforcement.
        """
        current_url = url
        redirect_count = 0
        pinned_targets: dict[tuple[str, int], str] = {}

        merged_headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ta;q=0.8",
        }
        if headers:
            merged_headers.update(headers)

        transport = self._create_transport(pinned_targets)
        should_close_transport = self._custom_transport is None

        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                follow_redirects=False,
                trust_env=False,
                transport=transport,
            ) as client:
                while True:
                    # 1. Validate URL, port, credentials, and resolve + pin public IP
                    target = resolve_and_validate_url(current_url, allowed_ports=self.allowed_ports)
                    pinned_targets[(target.hostname, target.port)] = target.pinned_ip

                    # 2. Cross-process rate limit per domain (respecting Crawl-delay if set)
                    await self.rate_limiter.wait_for_domain(
                        target.hostname,
                        min_interval_override=min_interval_override,
                    )

                    # 3. Stream response without auto-following redirects
                    req_kwargs: dict[str, Any] = {"headers": merged_headers}
                    if content is not None and method.upper() not in ("GET", "HEAD"):
                        req_kwargs["content"] = content

                    async with client.stream(method.upper(), current_url, **req_kwargs) as stream_resp:
                        if stream_resp.is_redirect:
                            redirect_count += 1
                            if redirect_count > max_redirects:
                                raise httpx.TooManyRedirects(f"Exceeded max redirects ({max_redirects})")

                            location = stream_resp.headers.get("location")
                            if not location:
                                return httpx.Response(
                                    status_code=stream_resp.status_code,
                                    headers=stream_resp.headers,
                                    content=b"",
                                    request=stream_resp.request,
                                )
                            next_url = urllib.parse.urljoin(current_url, location.strip())
                            resolve_and_validate_url(next_url, allowed_ports=self.allowed_ports)
                            current_url = next_url
                            if stream_resp.status_code in (301, 302, 303) and method.upper() not in ("GET", "HEAD"):
                                method = "GET"
                                content = None
                            continue

                        # 4. Enforce Content-Length limit before reading stream
                        content_length = stream_resp.headers.get("content-length")
                        if content_length:
                            try:
                                if int(content_length) > max_bytes:
                                    raise ResponseSizeLimitError(
                                        f"Response Content-Length {content_length} exceeds limit of {max_bytes} bytes"
                                    )
                            except ValueError:
                                pass

                        # 5. Stream body incrementally and abort immediately if byte limit exceeded
                        chunks: list[bytes] = []
                        total_bytes = 0
                        async for chunk in stream_resp.aiter_bytes():
                            total_bytes += len(chunk)
                            if total_bytes > max_bytes:
                                raise ResponseSizeLimitError(
                                    f"Response body exceeded limit of {max_bytes} bytes during streaming"
                                )
                            chunks.append(chunk)

                        body = b"".join(chunks)
                        clean_headers = httpx.Headers(
                            [
                                (k, v)
                                for k, v in stream_resp.headers.raw
                                if k.lower() not in (b"content-encoding", b"transfer-encoding", b"content-length")
                            ]
                        )
                        response = httpx.Response(
                            status_code=stream_resp.status_code,
                            headers=clean_headers,
                            content=body,
                            request=stream_resp.request,
                        )
                        if response.status_code in (403, 429, 503):
                            self.invalidate_robots_cache(current_url)
                        if raise_for_status:
                            response.raise_for_status()
                        return response
        finally:
            if should_close_transport and hasattr(transport, "aclose"):
                try:
                    await transport.aclose()
                except Exception:
                    pass

    async def handle_playwright_route(
        self,
        route: Any,
        *,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        """
        Playwright route handler enforcing the exact same outbound URL, IP-pinning,
        redirect, and byte-limit policy on all browser main-frame and subresource requests.
        """
        request = route.request
        req_url = request.url

        try:
            resolve_and_validate_url(req_url, allowed_ports=self.allowed_ports)
        except (SSRFProtectionError, ValueError) as exc:
            logger.warning("Blocked Playwright request to '%s': %s", req_url, exc)
            await route.abort("accessdenied")
            return

        try:
            req_headers = dict(getattr(request, "headers", {}) or {})
            for drop_h in ("host", "content-length", "connection"):
                req_headers.pop(drop_h, None)

            post_data = getattr(request, "post_data_buffer", None)
            resp = await self._send_pinned_request(
                getattr(request, "method", "GET"),
                req_url,
                headers=req_headers,
                content=post_data,
                max_bytes=max_bytes,
                raise_for_status=False,
            )
            fulfill_headers = {
                k: v for k, v in resp.headers.items()
                if k.lower() not in ("transfer-encoding", "content-encoding", "content-length")
            }
            await route.fulfill(
                status=resp.status_code,
                headers=fulfill_headers,
                body=resp.content,
            )
        except (SSRFProtectionError, ValueError, ResponseSizeLimitError) as exc:
            logger.warning("Blocked Playwright subresource/response for '%s': %s", req_url, exc)
            await route.abort("accessdenied")
        except Exception as exc:
            logger.debug("Playwright routed fetch failed for '%s': %s", req_url, exc)
            await route.abort("failed")

    async def render_with_playwright(
        self,
        url: str,
        *,
        max_bytes: int = MAX_RESPONSE_BYTES,
    ) -> str:
        """
        Renders dynamic client-side DOM using Playwright headless Chromium with:
        - Pre-validated target URL
        - Service workers blocked (`service_workers="block"`)
        - All main and subresource requests routed through the IP-pinned outbound policy
        """
        resolve_and_validate_url(url, allowed_ports=self.allowed_ports)

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            logger.warning("Playwright is not installed in the current environment; skipping dynamic rendering")
            return ""

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True,
                args=["--disable-background-networking"],
            )
            try:
                context = await browser.new_context(
                    user_agent=self.user_agent,
                    service_workers="block",
                )
                await context.route(
                    "**/*",
                    lambda route: self.handle_playwright_route(route, max_bytes=max_bytes),
                )
                page = await context.new_page()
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
        Fetches a URL with strict URL/DNS validation, connection-level IP pinning,
        per-hop redirect validation, streaming byte limits, fail-closed robots.txt enforcement,
        cross-process rate limiting, and optional hardened Playwright SPA rendering.
        """
        crawl_delay_override: float | None = None

        # 1. Evaluate robots.txt policy (fail-closed on robots_disallowed and robots_unknown)
        if check_robots:
            decision = await self.evaluate_robots_policy(url)
            if decision.status != "robots_allowed":
                raise RobotsDisallowedError(
                    f"URL '{url}' blocked ({decision.status}): {decision.reason}",
                    decision=decision,
                )
            crawl_delay_override = decision.crawl_delay

        # 2. Execute IP-pinned, streaming HTTP request
        response = await self._send_pinned_request(
            "GET",
            url,
            headers=headers,
            max_redirects=max_redirects,
            max_bytes=max_bytes,
            raise_for_status=True,
            min_interval_override=crawl_delay_override,
        )

        # 3. Check for empty SPA skeleton and dynamically render DOM via hardened Playwright
        if render_spa and response.status_code == 200:
            content_type = response.headers.get("content-type", "").lower()
            if ("text/html" in content_type or "<html" in response.text[:200].lower()) and is_spa_skeleton(response.text):
                logger.info("Empty SPA skeleton detected for %s; rendering dynamic DOM with Playwright", url)
                try:
                    rendered_html = await self.render_with_playwright(url, max_bytes=max_bytes)
                    if rendered_html and not is_spa_skeleton(rendered_html):
                        return httpx.Response(
                            status_code=response.status_code,
                            headers=response.headers,
                            text=rendered_html,
                            request=response.request,
                        )
                except Exception as exc:
                    logger.warning("Playwright rendering failed for %s: %s", url, exc)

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
