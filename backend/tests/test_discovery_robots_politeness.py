import asyncio
import multiprocessing
import socket
import time
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine, text

from app.discovery.fetcher import (
    DomainRateLimiter,
    RobotsDisallowedError,
    SafeFetcher,
)
from app.discovery.service import run_discovery_for_source
from app.models import DiscoverySource


def _fake_public_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port or 80))]


def _subprocess_reserve_worker(db_url: str, domain: str, interval: float, queue):
    """Runs inside a separate OS Python process to verify cross-process rate limiting."""
    import asyncio as _asyncio
    from sqlalchemy import create_engine as _create_engine
    from app.discovery.fetcher import DomainRateLimiter as _Limiter

    async def _run():
        eng = _create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 30})
        limiter = _Limiter(min_interval_seconds=interval, db_engine=eng)
        await limiter.wait_for_domain(domain)
        queue.put(time.monotonic())
        eng.dispose()

    _asyncio.run(_run())


@pytest.mark.anyio
async def test_robots_200_enforces_allow_and_disallow_without_fetching_disallowed():
    fetched_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched_paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200,
                text="User-agent: *\nDisallow: /private\nAllow: /events\nCrawl-delay: 0\n",
            )
        return httpx.Response(200, text="<html><body>Events</body></html>")

    fetcher = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(handler))
    with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
        resp = await fetcher.fetch("https://events.example.org/events", render_spa=False)
        assert resp.status_code == 200
        assert fetcher.last_robots_decision is not None
        assert fetcher.last_robots_decision.status == "robots_allowed"

        with pytest.raises(RobotsDisallowedError) as exc_info:
            await fetcher.fetch("https://events.example.org/private/secret", render_spa=False)

    assert exc_info.value.decision is not None
    assert exc_info.value.decision.status == "robots_disallowed"
    # /private/secret must NEVER be fetched
    assert "/private/secret" not in fetched_paths


@pytest.mark.anyio
async def test_robots_404_follows_documented_allow_policy():
    fetched_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched_paths.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404, text="Not Found")
        return httpx.Response(200, text="<html><body>OK</body></html>")

    fetcher = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(handler))
    with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
        resp = await fetcher.fetch("https://no-robots.example.org/events", render_spa=False)

    assert resp.status_code == 200
    assert fetcher.last_robots_decision is not None
    assert fetcher.last_robots_decision.status == "robots_allowed"
    assert fetcher.last_robots_decision.status_code == 404
    assert "404" in fetcher.last_robots_decision.reason
    assert "/events" in fetched_paths


@pytest.mark.anyio
async def test_robots_403_429_5xx_and_timeout_block_crawling_until_retry_succeeds():
    for status_code, expected_status in [
        (403, "robots_disallowed"),
        (429, "robots_unknown"),
        (500, "robots_unknown"),
        (503, "robots_unknown"),
    ]:
        target_calls = {"count": 0}
        robots_calls = {"count": 0}
        mode = {"recover": False}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/robots.txt":
                robots_calls["count"] += 1
                if mode["recover"]:
                    return httpx.Response(200, text="User-agent: *\nAllow: /\n")
                return httpx.Response(status_code, headers={"Retry-After": "1"})
            target_calls["count"] += 1
            return httpx.Response(200, text="<html><body>Should not reach before recovery</body></html>")

        fetcher = SafeFetcher(
            rate_limit_interval=0.0,
            robots_error_ttl=30.0,
            transport=httpx.MockTransport(handler),
        )
        with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
            with pytest.raises(RobotsDisallowedError) as exc_info:
                await fetcher.fetch(f"https://s{status_code}.example.org/events", render_spa=False)

            assert exc_info.value.decision is not None
            assert exc_info.value.decision.status == expected_status
            assert exc_info.value.decision.status_code == status_code
            assert target_calls["count"] == 0

            # Still blocked while cached within TTL (does not re-hit robots.txt or target)
            with pytest.raises(RobotsDisallowedError):
                await fetcher.fetch(f"https://s{status_code}.example.org/events", render_spa=False)
            assert robots_calls["count"] == 1
            assert target_calls["count"] == 0

            # Once cache is invalidated and server recovers to 200, crawling succeeds
            mode["recover"] = True
            fetcher.invalidate_robots_cache(f"https://s{status_code}.example.org")
            resp = await fetcher.fetch(f"https://s{status_code}.example.org/events", render_spa=False)
            assert resp.status_code == 200
            assert target_calls["count"] == 1
            assert fetcher.last_robots_decision.status == "robots_allowed"

    # Timeout case
    target_calls_timeout = {"count": 0}

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            raise httpx.ReadTimeout("robots.txt timed out")
        target_calls_timeout["count"] += 1
        return httpx.Response(200, text="OK")

    fetcher_to = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(timeout_handler))
    with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
        with pytest.raises(RobotsDisallowedError) as exc_to:
            await fetcher_to.fetch("https://timeout.example.org/events", render_spa=False)

    assert exc_to.value.decision is not None
    assert exc_to.value.decision.status == "robots_unknown"
    assert target_calls_timeout["count"] == 0


@pytest.mark.anyio
async def test_robots_malformed_responses_fail_closed():
    malformed_payloads = [
        b"<!DOCTYPE html><html><body>Login Required</body></html>",
        b'{"error": "not a robots file"}',
        b"Disallow: /\n",  # Missing User-agent group
        b"\x00\x01\xff\xfe",  # Binary/invalid UTF-8
        b"random garbage without colons",
    ]

    for idx, payload in enumerate(malformed_payloads):
        target_hit = {"called": False}

        def handler(request: httpx.Request, body=payload) -> httpx.Response:
            if request.url.path == "/robots.txt":
                return httpx.Response(200, content=body)
            target_hit["called"] = True
            return httpx.Response(200, text="OK")

        fetcher = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(handler))
        with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
            with pytest.raises(RobotsDisallowedError) as exc_info:
                await fetcher.fetch(f"https://malformed-{idx}.example.org/events", render_spa=False)

        assert exc_info.value.decision is not None
        assert exc_info.value.decision.status == "robots_unknown"
        assert target_hit["called"] is False


@pytest.mark.anyio
async def test_robots_cache_bounded_ttl_and_eviction():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="User-agent: *\nAllow: /\n")

    fetcher = SafeFetcher(
        rate_limit_interval=0.0,
        robots_cache_ttl=0.05,
        robots_max_cache_entries=2,
        transport=httpx.MockTransport(handler),
    )
    with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
        await fetcher.evaluate_robots_policy("https://a.example.org/events")
        await fetcher.evaluate_robots_policy("https://b.example.org/events")
        await fetcher.evaluate_robots_policy("https://c.example.org/events")
        # Bounded cache size <= 2 (oldest "a" evicted)
        assert len(fetcher._robots_cache) == 2
        assert "https://a.example.org" not in fetcher._robots_cache

        # Wait for TTL expiration -> re-fetches on next call
        await asyncio.sleep(0.08)
        prev_fetched_at = fetcher._robots_cache["https://c.example.org"].fetched_at
        pol = await fetcher.evaluate_robots_policy("https://c.example.org/events")
        assert pol.fetched_at > prev_fetched_at


def test_rate_limiter_enforced_across_worker_processes(tmp_path):
    db_file = tmp_path / "ratelimit.db"
    db_url = f"sqlite:///{db_file}"
    eng = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 30})
    with eng.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE domain_rate_limits ("
                "domain VARCHAR(255) PRIMARY KEY, "
                "next_allowed_at FLOAT NOT NULL, "
                "crawl_delay FLOAT, "
                "updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
            )
        )
    eng.dispose()

    ctx = multiprocessing.get_context("spawn")
    q = ctx.Queue()
    interval = 0.6
    p1 = ctx.Process(target=_subprocess_reserve_worker, args=(db_url, "shared.example.org", interval, q))
    p2 = ctx.Process(target=_subprocess_reserve_worker, args=(db_url, "shared.example.org", interval, q))
    p1.start()
    p2.start()
    p1.join(timeout=15)
    p2.join(timeout=15)

    assert p1.exitcode == 0
    assert p2.exitcode == 0
    t1 = q.get(timeout=5)
    t2 = q.get(timeout=5)
    gap = abs(t2 - t1)
    assert gap >= interval * 0.8, f"Expected cross-process rate limit gap >= {interval * 0.8}s, got {gap:.3f}s"


@pytest.mark.anyio
async def test_discovery_run_records_robots_decision_and_reason(db):
    # 1. Failing robots (503 -> robots_unknown)
    src_err = DiscoverySource(
        name="Blocked Robots 503 Source",
        base_url="https://robots503.example.org/events",
        source_type="html",
        is_enabled=True,
        robots_allowed=True,
    )
    db.add(src_err)
    db.commit()
    db.refresh(src_err)

    def err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, text="<html></html>")

    fetcher_err = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(err_handler))
    with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
        run_err = await run_discovery_for_source(db, src_err.id, fetcher_err)

    db.refresh(src_err)
    assert run_err.status == "failed"
    assert run_err.metrics["robots_decision"] == "robots_unknown"
    assert "503" in run_err.metrics["robots_reason"]
    assert src_err.robots_allowed is False

    # 2. Allowed robots (404 -> robots_allowed)
    src_ok = DiscoverySource(
        name="Allowed Robots 404 Source",
        base_url="https://robots404.example.org/events",
        source_type="html",
        is_enabled=True,
        robots_allowed=False,
    )
    db.add(src_ok)
    db.commit()
    db.refresh(src_ok)

    html = """<article class="event-card">
      <h2>Chennai FOSS Summit 2027</h2>
      <time datetime="2027-02-15T10:00:00+05:30">15 February 2027</time>
      <p>Annual open source conference hosted by Anna University in Chennai, Tamil Nadu.</p>
      <a href="https://robots404.example.org/register">Register</a>
    </article>"""

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=html)

    fetcher_ok = SafeFetcher(rate_limit_interval=0.0, transport=httpx.MockTransport(ok_handler))
    with patch("socket.getaddrinfo", side_effect=_fake_public_dns):
        run_ok = await run_discovery_for_source(db, src_ok.id, fetcher_ok)

    db.refresh(src_ok)
    assert run_ok.status == "success"
    assert run_ok.metrics["robots_decision"] == "robots_allowed"
    assert "404" in run_ok.metrics["robots_reason"]
    assert src_ok.robots_allowed is True

