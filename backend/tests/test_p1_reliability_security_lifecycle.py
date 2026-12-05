from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.core.security import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    create_access_token,
    decode_access_token,
    login_rate_limiter,
)
from app.discovery.lifecycle import expire_past_events
from app.discovery.locking import acquire_lease, is_lease_active, release_lease
from app.discovery.search import run_search_campaign
from app.discovery.service import (
    SourceLockedError,
    refresh_published_events,
    run_discovery_for_source,
)
from app.models import (
    AdminAuditLog,
    DiscoveryRun,
    DiscoverySource,
    DistributedLock,
    Event,
    EventAuditLog,
    EventFieldEvidence,
    EventSnapshot,
    EventSource,
    SearchCampaign,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
KOLKATA_TZ = ZoneInfo("Asia/Kolkata")


def _future(days: int = 20) -> datetime:
    return (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0)


# =========================================================
# Issue 5 — Distributed locking & single scheduler
# =========================================================

def test_embedded_scheduler_disabled_by_default_and_lease_recovery(db):
    fresh = Settings()
    assert fresh.embedded_worker_enabled is False

    now = datetime.now(timezone.utc)
    owner1 = acquire_lease(db, "scheduler:search_campaign", owner_id="worker-1", lease_seconds=60, as_of=now)
    assert owner1 == "worker-1"
    assert is_lease_active(db, "scheduler:search_campaign", as_of=now) is True

    # Second replica cannot acquire active lease
    owner2 = acquire_lease(db, "scheduler:search_campaign", owner_id="worker-2", lease_seconds=60, as_of=now)
    assert owner2 is None

    # After simulated worker crash (lease expiry), another worker recovers the lease
    expired_time = now + timedelta(seconds=61)
    recovered_owner = acquire_lease(
        db, "scheduler:search_campaign", owner_id="worker-2", lease_seconds=60, as_of=expired_time
    )
    assert recovered_owner == "worker-2"
    assert release_lease(db, "scheduler:search_campaign", "worker-2") is True
    assert is_lease_active(db, "scheduler:search_campaign", as_of=expired_time) is False


@pytest.mark.anyio
async def test_active_source_lease_blocks_concurrent_replica(db):
    src = DiscoverySource(
        name="Locked Test Source",
        base_url="https://events.annauniv.edu/rss.xml",
        source_type="rss",
        region="Chennai",
        is_enabled=True,
    )
    db.add(src)
    db.commit()
    db.refresh(src)

    holder = acquire_lease(db, f"source:{src.id}", owner_id="other-worker", lease_seconds=300)
    assert holder == "other-worker"

    with pytest.raises(SourceLockedError):
        await run_discovery_for_source(db, src.id, fetcher=AsyncMock())

    release_lease(db, f"source:{src.id}", "other-worker")


@pytest.mark.anyio
async def test_active_search_campaign_lease_returns_running_idempotently(db):
    running = SearchCampaign(region="Tamil Nadu", status="running")
    db.add(running)
    db.commit()
    db.refresh(running)

    holder = acquire_lease(db, "scheduler:search_campaign", owner_id="replica-a", lease_seconds=300)
    assert holder == "replica-a"

    res = await run_search_campaign(db, fetcher=AsyncMock())
    assert res.id == running.id
    assert res.status == "running"

    release_lease(db, "scheduler:search_campaign", "replica-a")


# =========================================================
# Issue 6 — Source archival & field-level evidence + audit
# =========================================================

@pytest.mark.anyio
async def test_archiving_source_preserves_events_runs_links_snapshots_and_evidence(
    db, client, admin_headers
):
    start = _future(25)
    date_iso = start.date().isoformat()
    src = DiscoverySource(
        name="Anna Univ Events RSS",
        base_url="https://events.annauniv.edu/feed.xml",
        source_type="rss",
        region="Chennai",
        is_enabled=True,
    )
    db.add(src)
    db.commit()
    db.refresh(src)

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Anna University</title>
        <item>
          <title>Chennai Distributed Systems Workshop {start.year}</title>
          <link>https://events.annauniv.edu/dist-sys-{start.year}</link>
          <description>Hands-on workshop in Chennai on {date_iso} covering consensus and storage.</description>
          <pubDate>{start.strftime('%a, %d %b %Y 09:00:00 +0530')}</pubDate>
        </item>
      </channel>
    </rss>"""

    fetcher = AsyncMock()
    fetcher.fetch.side_effect = lambda url, **kw: (
        SimpleNamespace(status_code=200, text=rss_xml)
        if "feed.xml" in url
        else SimpleNamespace(
            status_code=200,
            text=f"<html><body><h1>Chennai Distributed Systems Workshop {start.year}</h1><p>Register in Chennai on {date_iso}.</p></body></html>",
        )
    )

    run = await run_discovery_for_source(db, src.id, fetcher=fetcher)
    assert run.events_created == 1

    ev = db.scalar(select(Event).where(Event.title == f"Chennai Distributed Systems Workshop {start.year}"))
    assert ev is not None and ev.is_published is True

    # Field-level evidence API & DB records exist
    ev_resp = client.get(f"/api/v1/admin/discovery/events/{ev.id}/evidence", headers=admin_headers)
    assert ev_resp.status_code == 200
    ev_rows = ev_resp.json()
    field_names = {r["field_name"] for r in ev_rows}
    assert {"title", "start_date", "city", "registration_url"}.issubset(field_names)
    for row in ev_rows:
        assert row["source_url"]
        assert row["extraction_method"]
        assert row["fetch_timestamp"]

    # Deleting via admin endpoint archives source non-destructively (204)
    del_resp = client.delete(f"/api/v1/admin/discovery/sources/{src.id}", headers=admin_headers)
    assert del_resp.status_code == 204

    db.expire_all()
    archived_src = db.get(DiscoverySource, src.id)
    assert archived_src is not None
    assert archived_src.is_archived is True
    assert archived_src.is_enabled is False
    assert archived_src.archived_at is not None

    # Default listing hides archived; include_archived=true exposes it
    assert all(s["id"] != src.id for s in client.get("/api/v1/admin/discovery/sources", headers=admin_headers).json()["items"])
    assert any(
        s["id"] == src.id
        for s in client.get("/api/v1/admin/discovery/sources?include_archived=true", headers=admin_headers).json()["items"]
    )

    # Published event, DiscoveryRun, EventSource, and EventSnapshot are all preserved!
    assert db.get(Event, ev.id) is not None
    assert db.get(DiscoveryRun, run.id) is not None
    assert db.scalar(select(EventSource).where(EventSource.event_id == ev.id, EventSource.source_id == src.id)) is not None
    assert db.scalar(select(EventSnapshot)) is not None


def test_alembic_0012_migration_preserves_existing_records_and_foreign_keys(tmp_path):
    from alembic import command
    from alembic.config import Config

    db_file = tmp_path / "mig_test.db"
    alembic_ini = REPO_ROOT / "backend" / "alembic.ini"
    cfg = Config(str(alembic_ini))
    cfg.set_main_option("script_location", str(REPO_ROOT / "backend" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")

    # Upgrade through 0011, insert pre-existing source/event/link via 0011 schema, then upgrade to 0012
    command.upgrade(cfg, "0011_validation_gates_and_quarantine")
    mig_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    future_iso = _future(15).isoformat()
    with mig_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO discovery_sources (name, base_url, source_type, is_enabled, region, crawl_interval, request_config) "
                "VALUES ('Pre-Migration Source', 'https://events.annauniv.edu/rss', 'rss', 1, 'Chennai', 60, '{}')"
            )
        )
        src_id = conn.execute(
            text("SELECT id FROM discovery_sources WHERE name = 'Pre-Migration Source'")
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO events (title, slug, description, organizer_name, organizer, registration_url, start_date, starts_at, status, is_published, event_type, mode, state, currency, is_featured, tags) "
                "VALUES ('Existing Migrated Event', 'existing-migrated-event', 'Pre-migration description in Chennai.', "
                "'Anna University', 'Anna University', 'https://events.annauniv.edu/reg', :start_dt, :start_dt, 'published', 1, 'other', 'offline', 'Tamil Nadu', 'INR', 0, '[]')"
            ),
            {"start_dt": future_iso},
        )
        ev_id = conn.execute(
            text("SELECT id FROM events WHERE slug = 'existing-migrated-event'")
        ).scalar_one()
        conn.execute(
            text(
                "INSERT INTO event_sources (event_id, source_id, source_event_url, canonical_url, content_hash) "
                "VALUES (:ev_id, :src_id, 'https://events.annauniv.edu/reg', 'https://events.annauniv.edu/reg', 'abc123')"
            ),
            {"ev_id": ev_id, "src_id": src_id},
        )

    command.upgrade(cfg, "0012_p1_locking_provenance_audit")
    with Session(mig_engine) as s:
        migrated_src = s.scalar(select(DiscoverySource).where(DiscoverySource.name == "Pre-Migration Source"))
        assert migrated_src is not None
        assert migrated_src.is_archived is False
        assert migrated_src.extraction_method == "html"
        assert migrated_src.reliability_score == 1.0
        migrated_ev = s.scalar(select(Event).where(Event.slug == "existing-migrated-event"))
        assert migrated_ev is not None
        assert migrated_ev.last_checked_at is None
        link = s.scalar(select(EventSource).where(EventSource.event_id == migrated_ev.id, EventSource.source_id == migrated_src.id))
        assert link is not None
    mig_engine.dispose()


# =========================================================
# Issue 7 — Lifecycle automation & change detection
# =========================================================

@pytest.mark.anyio
async def test_refresh_published_events_handles_disappearance_cancellation_contradictions_and_verified_updates(
    db, client
):
    now = datetime.now(timezone.utc)
    start = _future(20)
    new_start = _future(25)
    stale_check_time = now - timedelta(hours=48)

    # 1. Event whose page returns 404 -> becomes 'stale' and hidden from public API
    ev_stale = Event(
        title=f"Disappearing Hackathon {start.year}",
        slug=f"disappearing-hackathon-{start.year}",
        description="Hackathon in Chennai with hardware tracks.",
        organizer_name="Chennai Builders",
        registration_url="https://missing.example.org/event",
        official_website="https://missing.example.org/event",
        original_source_url="https://missing.example.org/event",
        start_date=start,
        city="Chennai",
        district="Chennai",
        venue="Chennai",
        status="published",
        is_published=True,
        last_checked_at=stale_check_time,
        update_history=[],
    )
    # 2. Event whose page now shows cancellation -> becomes 'cancelled' and hidden from upcoming
    ev_cancel = Event(
        title=f"Chennai IoT Meetup {start.year}",
        slug=f"chennai-iot-meetup-{start.year}",
        description="IoT builders meetup in Chennai with demos.",
        organizer_name="Chennai IoT",
        registration_url="https://cancel.example.org/iot",
        official_website="https://cancel.example.org/iot",
        original_source_url="https://cancel.example.org/iot",
        start_date=start,
        city="Chennai",
        district="Chennai",
        venue="Chennai",
        status="published",
        is_published=True,
        last_checked_at=stale_check_time,
        update_history=[],
    )
    # 3. Event whose updated JSON-LD has contradictory endDate < startDate -> quarantined, bad date NOT reflected
    ev_bad_update = Event(
        title=f"Coimbatore Systems Day {start.year}",
        slug=f"coimbatore-systems-day-{start.year}",
        description="Systems engineering conference in Coimbatore covering embedded Linux.",
        organizer_name="Kovai Systems",
        registration_url="https://badupdate.example.org/conf",
        official_website="https://badupdate.example.org/conf",
        original_source_url="https://badupdate.example.org/conf",
        start_date=start,
        end_date=start + timedelta(hours=5),
        city="Coimbatore",
        district="Coimbatore",
        venue="Coimbatore",
        status="published",
        is_published=True,
        last_checked_at=stale_check_time,
        update_history=[],
    )
    # 4. Event with verified date + venue update -> safely updated with audit trail
    ev_good_update = Event(
        title=f"Madurai AI Workshop {start.year}",
        slug=f"madurai-ai-workshop-{start.year}",
        description="Hands-on ML workshop in Madurai for college engineers.",
        organizer_name="Madurai AI Club",
        registration_url="https://goodupdate.example.org/ml",
        official_website="https://goodupdate.example.org/ml",
        original_source_url="https://goodupdate.example.org/ml",
        start_date=start,
        end_date=start + timedelta(hours=4),
        city="Madurai",
        district="Madurai",
        venue="Madurai Old Hall",
        status="published",
        is_published=True,
        last_checked_at=stale_check_time,
        update_history=[],
    )
    db.add_all([ev_stale, ev_cancel, ev_bad_update, ev_good_update])
    db.commit()

    async def fake_fetch(url: str, **kw):
        if "missing.example.org" in url:
            req = httpx.Request("GET", url)
            return SimpleNamespace(status_code=404, text="Not Found", request=req)
        if "cancel.example.org" in url:
            return SimpleNamespace(
                status_code=200,
                text="<html><body><h1>Chennai IoT Meetup</h1><p>Notice: This event cancelled due to venue maintenance.</p></body></html>",
            )
        if "badupdate.example.org" in url:
            bad_end = (new_start - timedelta(days=3)).isoformat()
            return SimpleNamespace(
                status_code=200,
                text=f"""<html><head><script type="application/ld+json">
                {{"@type": "Event", "name": "Coimbatore Systems Day {start.year}", "startDate": "{new_start.isoformat()}", "endDate": "{bad_end}"}}
                </script></head><body>Updated schedule on {new_start.date().isoformat()}.</body></html>""",
            )
        return SimpleNamespace(
            status_code=200,
            text=f"""<html><head><script type="application/ld+json">
            {{"@type": "Event", "name": "Madurai AI Workshop {start.year}", "startDate": "{new_start.isoformat()}", "endDate": "{(new_start + timedelta(hours=5)).isoformat()}", "location": {{"@type": "Place", "name": "Madurai New Auditorium"}}}}
            </script></head><body>Madurai AI Workshop rescheduled to {new_start.strftime('%B %d, %Y')} at Madurai New Auditorium.</body></html>""",
        )

    fetcher = AsyncMock()
    fetcher.fetch.side_effect = fake_fetch

    summary = await refresh_published_events(db, fetcher=fetcher, as_of=now)
    assert summary == {"checked": 4, "updated": 1, "cancelled": 1, "stale": 1, "quarantined": 1}

    db.expire_all()
    assert db.get(Event, ev_stale.id).status == "stale"
    assert db.get(Event, ev_stale.id).is_published is False
    assert db.get(Event, ev_cancel.id).status == "cancelled"
    assert db.get(Event, ev_cancel.id).is_published is False

    bad_refreshed = db.get(Event, ev_bad_update.id)
    assert bad_refreshed.status == "quarantined"
    assert bad_refreshed.is_published is False
    # Bad date must NOT overwrite original published start_date
    assert bad_refreshed.start_date.date() == start.date()

    good_refreshed = db.get(Event, ev_good_update.id)
    assert good_refreshed.status == "published"
    assert good_refreshed.venue == "Madurai New Auditorium"
    assert good_refreshed.start_date.date() == new_start.date()
    assert len(good_refreshed.audit_logs) >= 1

    # Cancelled & stale events do NOT appear in upcoming public API
    upcoming_titles = {item["title"] for item in client.get("/api/v1/events/upcoming").json()}
    assert ev_stale.title not in upcoming_titles
    assert ev_cancel.title not in upcoming_titles
    assert ev_bad_update.title not in upcoming_titles
    assert ev_good_update.title in upcoming_titles


def test_expiry_uses_asia_kolkata_and_hides_expired_from_upcoming(db, client):
    # Date-only event on 2026-12-01 in IST expires after 2026-12-01 23:59:59 IST (= 18:29:59 UTC)
    ist_start = datetime(2026, 12, 1, 0, 0, tzinfo=KOLKATA_TZ).astimezone(timezone.utc)
    ev = Event(
        title="Chennai December Summit",
        slug="chennai-december-summit",
        description="Single-day summit in Chennai.",
        organizer_name="Chennai Tech",
        registration_url="https://example.org/summit",
        start_date=ist_start,
        tags=["date_only"],
        status="published",
        is_published=True,
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)

    # At 2026-12-01 23:00 IST -> still active in Tamil Nadu!
    before_midnight_ist = datetime(2026, 12, 1, 23, 0, tzinfo=KOLKATA_TZ)
    assert expire_past_events(db, as_of=before_midnight_ist) == 0

    # At 2026-12-02 00:05 IST -> expired in Asia/Kolkata!
    after_midnight_ist = datetime(2026, 12, 2, 0, 5, tzinfo=KOLKATA_TZ)
    assert expire_past_events(db, as_of=after_midnight_ist) == 1

    db.refresh(ev)
    assert ev.status == "expired"
    assert ev.is_published is False
    audit = db.scalar(select(EventAuditLog).where(EventAuditLog.event_id == ev.id, EventAuditLog.action == "expired"))
    assert audit is not None

    upcoming_titles = {item["title"] for item in client.get("/api/v1/events/upcoming").json()}
    assert "Chennai December Summit" not in upcoming_titles


# =========================================================
# Issue 8 — Login rate limiting, JWT claims/rotation, Cookies & CSRF
# =========================================================

def test_login_rate_limiting_httponly_cookie_csrf_and_audit_logging(client, db):
    login_rate_limiter.reset()

    # 1. Progressive throttling after repeated failed attempts
    for idx in range(4):
        resp = client.post(
            "/api/v1/admin/login",
            json={"email": settings.admin_email, "password": "wrong-password"},
        )
        assert resp.status_code == 401

    throttled = client.post(
        "/api/v1/admin/login",
        json={"email": settings.admin_email, "password": "wrong-password"},
    )
    assert throttled.status_code == 429
    assert "Retry-After" in throttled.headers

    blocked_even_with_valid = client.post(
        "/api/v1/admin/login",
        json={"email": settings.admin_email, "password": settings.admin_password},
    )
    assert blocked_even_with_valid.status_code == 429

    login_rate_limiter.reset()

    # 2. Successful login sets HttpOnly SameSite admin_session cookie + CSRF cookie
    ok_resp = client.post(
        "/api/v1/admin/login",
        json={"email": settings.admin_email, "password": settings.admin_password},
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["csrf_token"]

    set_cookie_headers = ok_resp.headers.get_list("set-cookie")
    session_cookie_header = next(h for h in set_cookie_headers if h.startswith(f"{SESSION_COOKIE_NAME}="))
    assert "HttpOnly" in session_cookie_header
    assert "SameSite=lax" in session_cookie_header or "samesite=lax" in session_cookie_header.lower()

    # 3. Mutating cookie-auth request WITHOUT X-CSRF-Token fails with 403 CSRF validation failed
    csrf_fail = client.post("/api/v1/admin/categories", json={"name": "No CSRF Cat"})
    assert csrf_fail.status_code == 403
    assert "CSRF" in csrf_fail.json()["detail"]

    # 4. Mutating cookie-auth request WITH matching X-CSRF-Token succeeds
    csrf_ok = client.post(
        "/api/v1/admin/categories",
        json={"name": "With CSRF Cat"},
        headers={CSRF_HEADER_NAME: body["csrf_token"]},
    )
    assert csrf_ok.status_code == 201

    # 5. Audit logs capture auth & logout events
    me_resp = client.get("/api/v1/admin/me")
    assert me_resp.status_code == 200 and me_resp.json()["email"] == settings.admin_email

    logout_resp = client.post("/api/v1/admin/logout", headers={CSRF_HEADER_NAME: body["csrf_token"]})
    assert logout_resp.status_code == 200

    # After logout, cookie session is invalid
    assert client.get("/api/v1/admin/me").status_code == 401

    actions = [
        log.action
        for log in db.scalars(select(AdminAuditLog).order_by(AdminAuditLog.id.asc())).all()
    ]
    assert "login_failed" in actions
    assert "login_throttled" in actions
    assert "login_success" in actions
    assert "logout" in actions


def test_jwt_expiry_claims_and_secret_rotation(monkeypatch):
    # Expired token is rejected
    expired = create_access_token("admin@example.com", expires_delta_seconds=-5)
    with pytest.raises(Exception):
        decode_access_token(expired)

    # Secret rotation: token signed by previous key still accepted after SECRET_KEY rotation
    old_key = "old-rotated-secret-key-at-least-32-chars"
    new_key = "new-rotated-secret-key-at-least-32-chars"
    token_from_old_key = create_access_token("admin@example.com", signing_key=old_key)

    monkeypatch.setattr(settings, "secret_key", new_key)
    monkeypatch.setattr(settings, "jwt_previous_secret_keys", old_key)
    assert decode_access_token(token_from_old_key) == "admin@example.com"


# =========================================================
# Issue 9 — Search configuration propagation & validation
# =========================================================

@pytest.mark.anyio
async def test_search_config_validation_and_compose_propagation(db):
    # Missing/empty search URL when search enabled raises validation error
    with pytest.raises(ValueError, match="DISCOVERY_SEARCH_URL"):
        Settings(
            discovery_search_enabled=True,
            discovery_search_url="",
            searxng_url="",
            searxng_base_url="",
        )

    # Localhost search URL in production raises validation error
    with pytest.raises(ValueError, match="localhost"):
        Settings(
            app_env="production",
            secret_key="a" * 36,
            admin_password="SuperStrongAdminPassword1!",
            database_url="postgresql+psycopg://event_discovery:StrongDbPass99!@db:5432/event_discovery",
            discovery_search_enabled=True,
            discovery_search_url="http://localhost:8080",
            searxng_url="http://localhost:8080",
        )

    # Verify Compose forwards all autonomous search env vars to BOTH api and worker
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    expected_vars = {
        "DISCOVERY_SEARCH_ENABLED",
        "DISCOVERY_SEARCH_URL",
        "DISCOVERY_SEARCH_INTERVAL_MINUTES",
        "DISCOVERY_SEARCH_MAX_QUERIES",
        "DISCOVERY_SEARCH_RESULTS_PER_QUERY",
        "DISCOVERY_SEARCH_LANGUAGES",
        "SEARXNG_URL",
        "SEARXNG_BASE_URL",
    }
    for svc_name in ("api", "worker"):
        env_keys = set(compose["services"][svc_name]["environment"].keys())
        assert expected_vars.issubset(env_keys), f"Missing search vars on {svc_name}: {expected_vars - env_keys}"

    # When SearXNG is required and unreachable, run_search_campaign raises a clear RuntimeError
    with pytest.raises(RuntimeError, match="SearXNG"):
        await run_search_campaign(db, require_searxng=True)
