from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from app.discovery.service import recheck_quarantined_events, run_discovery_for_source
from app.discovery.validator import (
    TamilNaduScopeVerifier,
    validate_candidate,
    verify_organizer_credibility,
    verify_registration_url_relevance,
)
from app.models import DiscoverySource, Event, VerifiedOrganizer


def _future(days: int = 30) -> datetime:
    return (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0)


def test_chennai_in_person_event_qualifies_and_stores_evidence():
    start = _future(30)
    res = validate_candidate(
        title=f"Chennai Open Source Symposium {start.year}",
        description="Full-day developer conference covering Linux, cloud native systems, and open source projects in Chennai.",
        start_date=start,
        end_date=start + timedelta(hours=6),
        registration_url="https://chennai-foss.example.org/events/register",
        organizer_name="Chennai FOSS Collective",
        venue="Chennai Trade Centre, Nandambakkam, Chennai",
        city="Chennai",
        mode="offline",
        verbatim_evidence_quote=f"Join us on {start.strftime('%B %d, %Y')} at Chennai Trade Centre.",
    )
    assert res.is_valid is True
    assert res.validation_outcome == "auto_published"
    assert res.confidence_score >= 0.80
    assert res.evidence["location_verified"] is True
    assert res.evidence["scope_verification"]["scope_type"] == "tamil_nadu_physical"
    assert res.evidence["gates"]["tamil_nadu_eligible"] is True
    assert res.evidence["gates"]["date_evidence_supported"] is True
    assert res.evidence["decision"] == "auto_published"
    assert len(res.decision_reasons) >= 3
    assert res.evidence["decision_reasons"] == res.decision_reasons


def test_coimbatore_hybrid_event_requires_physical_tn_venue():
    start = _future(25)
    ok_res = validate_candidate(
        title=f"Coimbatore Embedded Systems Summit {start.year}",
        description="Hybrid hardware and firmware engineering conference live from Coimbatore with remote streaming.",
        start_date=start,
        registration_url="https://coimbatore-tech.example.org/register",
        organizer_name="Kovai Systems Forum",
        venue="CODISSIA Trade Fair Complex, Coimbatore",
        city="Coimbatore",
        mode="hybrid",
        verbatim_evidence_quote=f"Coimbatore hybrid summit scheduled for {start.date().isoformat()}.",
    )
    assert ok_res.is_valid is True
    assert ok_res.validation_outcome == "auto_published"
    assert ok_res.evidence["scope_verification"]["scope_type"] == "tamil_nadu_hybrid"

    missing_venue_res = validate_candidate(
        title=f"Global Hybrid AI Summit {start.year}",
        description="A hybrid webinar and conference open worldwide via video stream.",
        start_date=start,
        registration_url="https://global-hybrid.example.org/register",
        organizer_name="Global Events Org",
        venue="",
        city="",
        mode="hybrid",
        verbatim_evidence_quote=f"Live worldwide stream on {start.date().isoformat()}.",
    )
    assert missing_venue_res.is_valid is False
    assert missing_venue_res.validation_outcome != "auto_published"
    assert missing_venue_res.evidence["gates"]["tamil_nadu_eligible"] is False
    assert missing_venue_res.evidence["scope_verification"]["scope_type"] == "hybrid_missing_tn_venue"


def test_generic_global_webinar_cannot_qualify_just_for_being_online():
    start = _future(20)
    res = validate_candidate(
        title=f"Global Cloud Native Webinar {start.year}",
        description="Join developers worldwide on Zoom for a virtual webinar about Kubernetes cost optimization and SRE practices.",
        start_date=start,
        registration_url="https://global-webinars.example.com/k8s-register",
        organizer_name="CloudWebinar Worldwide Inc",
        venue=None,
        city=None,
        mode="online",
        verbatim_evidence_quote=f"Free global online Zoom webinar on {start.strftime('%B %d, %Y')}.",
    )
    assert res.is_valid is False
    assert res.validation_outcome == "rejected"
    assert res.evidence["location_verified"] is False
    assert res.evidence["scope_verification"]["scope_type"] == "online_global_unscoped"
    assert res.evidence["gates"]["tamil_nadu_eligible"] is False


def test_online_event_with_verified_tn_organizer_or_explicit_tn_targeting_qualifies():
    start = _future(18)
    verifier = TamilNaduScopeVerifier()

    targeted = verifier.verify(
        {
            "title": f"Tamil Nadu Student Startup Pitch Webinar {start.year}",
            "description": "Online pitch preparation session specifically for college founders across Tamil Nadu.",
            "mode": "online",
        }
    )
    assert targeted.eligible is True
    assert targeted.scope_type == "online_tn_targeted"

    org_hosted = validate_candidate(
        title=f"Data Systems Virtual Research Colloquium {start.year}",
        description="Online technical seminar series covering distributed databases and ML systems.",
        start_date=start,
        registration_url="https://events.iitm.ac.in/colloquium",
        organizer_name="IIT Madras",
        mode="online",
        verbatim_evidence_quote=f"Online colloquium hosted on {start.date().isoformat()}.",
    )
    assert org_hosted.is_valid is True
    assert org_hosted.validation_outcome == "auto_published"
    assert org_hosted.evidence["scope_verification"]["scope_type"] == "online_verified_tn_organizer"
    assert org_hosted.evidence["organizer_verification"]["accredited"] is True


def test_fake_organizer_with_college_keyword_is_not_accredited():
    res = validate_candidate(
        title="Suspicious Campus Tech Expo 2027",
        description="Technology showcase taking place in Chennai with demo booths and workshops.",
        start_date=_future(45),
        registration_url="https://shady-marketing-domain.example.com/signup",
        organizer_name="Fake Scam College Events",
        city="Chennai",
        venue="Chennai",
        mode="offline",
    )
    assert res.evidence["accredited_organizer"] is False
    assert res.evidence["organizer_verification"]["accredited"] is False
    assert res.evidence["organizer_verification"]["verified_source"] == "unverified_named_organizer"

    org_check = verify_organizer_credibility(
        "Unregistered Community College Club",
        registration_url="https://random-blog.example.org/event",
    )
    assert org_check.accredited is False

    real_check = verify_organizer_credibility(
        "Anna University CEG",
        registration_url="https://events.annauniv.edu/symposium",
    )
    assert real_check.accredited is True
    assert real_check.is_tamil_nadu is True


def test_hard_gates_block_missing_expired_cancelled_invalid_url_and_contradictions():
    start = _future(35)
    base_kwargs = dict(
        title=f"Madurai Robotics Hackathon {start.year}",
        description="24-hour robotics and embedded AI hackathon in Madurai with hardware mentoring and demo day.",
        start_date=start,
        registration_url="https://madurai-robotics.example.org/register",
        organizer_name="Madurai Makers",
        venue="Madurai",
        city="Madurai",
        mode="offline",
        verbatim_evidence_quote=f"Scheduled on {start.strftime('%B %d, %Y')} in Madurai.",
    )

    # Missing start date
    r_missing_date = validate_candidate(**{**base_kwargs, "start_date": None})
    assert r_missing_date.is_valid is False
    assert r_missing_date.validation_outcome == "rejected"

    # Expired event
    past = datetime.now(timezone.utc) - timedelta(days=5)
    r_expired = validate_candidate(**{**base_kwargs, "start_date": past, "verbatim_evidence_quote": f"Held on {past.date().isoformat()}."})
    assert r_expired.is_valid is False
    assert r_expired.is_historical is True
    assert r_expired.validation_outcome == "rejected"

    # Cancelled event
    r_cancelled = validate_candidate(**{**base_kwargs, "description": base_kwargs["description"] + " Event cancelled due to maintenance."})
    assert r_cancelled.is_valid is False
    assert r_cancelled.is_cancelled is True
    assert r_cancelled.validation_outcome == "rejected"

    # Invalid / unsafe registration URL (embedded credentials & loopback)
    r_cred_url = validate_candidate(**{**base_kwargs, "registration_url": "https://user:pass@madurai-robotics.example.org/reg"})
    assert r_cred_url.is_valid is False
    assert r_cred_url.validation_outcome == "rejected"

    r_private_url = validate_candidate(**{**base_kwargs, "registration_url": "http://127.0.0.1:8080/internal"})
    assert r_private_url.is_valid is False
    assert r_private_url.validation_outcome == "rejected"

    # Contradictory end_date < start_date
    r_bad_range = validate_candidate(**{**base_kwargs, "end_date": start - timedelta(days=2)})
    assert r_bad_range.is_valid is False
    assert r_bad_range.validation_outcome == "rejected"

    # Contradictory quote date evidence vs start_date
    other_year = start.year + 2
    r_contradictory_quote = validate_candidate(**{**base_kwargs, "verbatim_evidence_quote": f"Madurai event scheduled for {other_year}."})
    assert r_contradictory_quote.is_valid is False
    assert r_contradictory_quote.validation_outcome == "rejected"
    assert r_contradictory_quote.evidence["date_evidence"]["contradictory"] is True

    # Unsupported date (quote present with no date anywhere) -> quarantined, never published
    r_unsupported_date = validate_candidate(
        title="Madurai Robotics Hackathon",
        description="24-hour robotics and embedded AI hackathon in Madurai with hardware mentoring and demo day.",
        start_date=start,
        registration_url="https://madurai-robotics.example.org/register",
        organizer_name="Madurai Makers",
        venue="Madurai",
        city="Madurai",
        mode="offline",
        verbatim_evidence_quote="Robotics showcase in Madurai for student builders.",
    )
    assert r_unsupported_date.is_valid is False
    assert r_unsupported_date.is_quarantined is True
    assert r_unsupported_date.validation_outcome == "quarantined"

    # Contradictory non-TN city vs TN title -> quarantined/rejected, never published
    r_loc_conflict = validate_candidate(
        title=f"Chennai AI Builders Meetup {start.year}",
        description="Developer meetup exploring open weights models and local inference.",
        start_date=start,
        registration_url="https://ai-builders.example.org/register",
        organizer_name="AI Builders",
        venue="Indiranagar, Bengaluru",
        city="Bengaluru",
        mode="offline",
        verbatim_evidence_quote=f"Scheduled on {start.date().isoformat()}.",
    )
    assert r_loc_conflict.is_valid is False
    assert r_loc_conflict.evidence["scope_verification"]["conflict"] is True


@pytest.mark.anyio
async def test_registration_url_reachability_and_relevance_check():
    # Unreachable 404 registration page
    req_404 = httpx.Request("GET", "https://events.example.org/dead-register")
    resp_404 = httpx.Response(404, request=req_404)
    fetcher_404 = AsyncMock()
    fetcher_404.fetch.side_effect = httpx.HTTPStatusError("404", request=req_404, response=resp_404)

    res_404 = await verify_registration_url_relevance(
        "https://events.example.org/dead-register",
        "Chennai Cloud Summit 2026",
        fetcher=fetcher_404,
    )
    assert res_404.reachable is False
    assert res_404.relevant is False

    # Unrelated 200 page (restaurant menu instead of cloud summit registration)
    fetcher_unrelated = AsyncMock()
    fetcher_unrelated.fetch.return_value = SimpleNamespace(
        status_code=200,
        text="<html><body><h1>Welcome to Bakery Shop</h1><p>Order fresh croissants and sourdough bread daily.</p></body></html>",
    )
    res_unrelated = await verify_registration_url_relevance(
        "https://bakery.example.org/menu",
        "Chennai Cloud Summit 2026",
        organizer_name="Tamil Cloud User Group",
        fetcher=fetcher_unrelated,
    )
    assert res_unrelated.reachable is True
    assert res_unrelated.relevant is False

    # Matching event registration page
    fetcher_ok = AsyncMock()
    fetcher_ok.fetch.return_value = SimpleNamespace(
        status_code=200,
        text="<html><body><h1>Chennai Cloud Summit 2026</h1><p>Register now for tickets and workshop schedule.</p></body></html>",
    )
    res_ok = await verify_registration_url_relevance(
        "https://events.example.org/cloud-summit",
        "Chennai Cloud Summit 2026",
        organizer_name="Tamil Cloud User Group",
        fetcher=fetcher_ok,
    )
    assert res_ok.reachable is True
    assert res_ok.relevant is True


@pytest.mark.anyio
async def test_pipeline_persists_evidence_and_autonomous_quarantine_recheck_promotes(db):
    start = _future(40)
    date_iso = start.date().isoformat()
    src = DiscoverySource(
        name="TN RSS Source",
        base_url="https://events.annauniv.edu/rss.xml",
        source_type="rss",
        region="Chennai",
        crawl_interval=60,
        is_enabled=True,
    )
    db.add(src)
    db.commit()
    db.refresh(src)

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Anna University Events</title>
        <item>
          <title>Chennai Systems Engineering Conclave {start.year}</title>
          <link>https://events.annauniv.edu/conclave-{start.year}</link>
          <description>Hands-on engineering conclave in Chennai hosted on {date_iso} covering distributed systems and firmware.</description>
          <pubDate>{start.strftime('%a, %d %b %Y 09:00:00 +0530')}</pubDate>
        </item>
        <item>
          <title>Worldwide Python Packaging Webinar {start.year}</title>
          <link>https://global-py.example.org/webinar</link>
          <description>Free virtual online Zoom webinar open worldwide for international Python maintainers on {date_iso}.</description>
          <pubDate>{start.strftime('%a, %d %b %Y 09:00:00 +0530')}</pubDate>
        </item>
      </channel>
    </rss>"""

    mock_fetcher = AsyncMock()

    async def fake_fetch(url: str, **kwargs):
        if "rss.xml" in url:
            return SimpleNamespace(status_code=200, text=rss_xml)
        if "global-py.example.org" in url:
            return SimpleNamespace(
                status_code=200,
                text=f"<html><body><h1>Worldwide Python Packaging Webinar {start.year}</h1><p>Register for global Zoom webinar on {date_iso}.</p></body></html>",
            )
        return SimpleNamespace(
            status_code=200,
            text=f"<html><body><h1>Chennai Systems Engineering Conclave {start.year}</h1><p>Register for Chennai conclave on {date_iso}.</p></body></html>",
        )

    mock_fetcher.fetch.side_effect = fake_fetch

    run = await run_discovery_for_source(db, src.id, fetcher=mock_fetcher)
    assert run.events_created == 1
    assert run.validation_failures == 1

    pub_event = db.scalar(select(Event).where(Event.title == f"Chennai Systems Engineering Conclave {start.year}"))
    assert pub_event is not None
    assert pub_event.is_published is True
    assert pub_event.validation_outcome == "auto_published"
    assert pub_event.validation_evidence["decision"] == "auto_published"
    assert pub_event.validation_evidence["organizer_verification"]["accredited"] is True
    assert pub_event.validation_evidence["gates"]["tamil_nadu_eligible"] is True

    # Global online webinar must NOT exist as a published event
    global_event = db.scalar(select(Event).where(Event.title == f"Worldwide Python Packaging Webinar {start.year}"))
    assert global_event is None

    # Create a quarantined candidate whose registration page temporarily had unrelated text,
    # then resolves on scheduled recheck -> promotes autonomously without manual intervention.
    quarantined = Event(
        title=f"Trichy Semiconductor Forum {start.year}",
        slug=f"trichy-semiconductor-forum-{start.year}",
        short_description="Semiconductor workshop in Tiruchirappalli",
        description=f"Full-day VLSI and semiconductor engineering workshop in Tiruchirappalli on {date_iso} covering chip design and verification.",
        start_date=start,
        end_date=start + timedelta(hours=5),
        organizer_name="NIT Trichy IEEE Chapter",
        registration_url="https://events.nitt.edu/vlsi-forum",
        official_website="https://events.nitt.edu/vlsi-forum",
        event_type="workshop",
        mode="offline",
        status="quarantined",
        city="Tiruchirappalli",
        district="Tiruchirappalli",
        venue="NIT Trichy",
        state="Tamil Nadu",
        is_published=False,
        confidence_score=0.75,
        validation_outcome="quarantined",
        validation_evidence={"decision": "quarantined", "decision_reasons": ["Registration page content temporarily unavailable"]},
        quarantine_reason="Registration page content temporarily unavailable",
        recheck_attempts=0,
        next_recheck_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        update_history=[],
    )
    db.add(quarantined)
    db.commit()
    db.refresh(quarantined)

    recheck_fetcher = AsyncMock()
    recheck_fetcher.fetch.return_value = SimpleNamespace(
        status_code=200,
        text=f"<html><body><h1>Trichy Semiconductor Forum {start.year}</h1><p>Register now at NIT Trichy for {date_iso}.</p></body></html>",
    )

    summary = await recheck_quarantined_events(db, fetcher=recheck_fetcher)
    assert summary["checked"] == 1
    assert summary["promoted"] == 1

    db.refresh(quarantined)
    assert quarantined.status == "published"
    assert quarantined.is_published is True
    assert quarantined.validation_outcome == "auto_published"
    assert quarantined.recheck_attempts == 1
    assert quarantined.next_recheck_at is None
    assert quarantined.quarantine_reason is None
    assert quarantined.validation_evidence["decision"] == "auto_published"
    assert quarantined.update_history[-1]["action"] == "promoted_from_quarantine"


@pytest.mark.anyio
async def test_quarantined_candidate_exhausting_rechecks_is_rejected(db):
    start = _future(30)
    date_iso = start.date().isoformat()
    q_event = Event(
        title=f"Unresolved Madurai Tech Talk {start.year}",
        slug=f"unresolved-madurai-tech-talk-{start.year}",
        short_description="Tech talk in Madurai",
        description=f"Embedded systems talk in Madurai scheduled on {date_iso} for engineering participants.",
        start_date=start,
        organizer_name="Madurai Tech Collective",
        registration_url="https://unrelated.example.org/home",
        official_website="https://unrelated.example.org/home",
        event_type="workshop",
        mode="offline",
        status="quarantined",
        city="Madurai",
        district="Madurai",
        venue="Madurai",
        state="Tamil Nadu",
        is_published=False,
        validation_outcome="quarantined",
        recheck_attempts=2,
        next_recheck_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        update_history=[],
    )
    db.add(q_event)
    db.commit()
    db.refresh(q_event)

    fetcher = AsyncMock()
    fetcher.fetch.return_value = SimpleNamespace(
        status_code=200,
        text="<html><body><h1>Real Estate Listings</h1><p>Browse apartments for rent.</p></body></html>",
    )

    summary = await recheck_quarantined_events(db, fetcher=fetcher, max_attempts=3)
    assert summary["checked"] == 1
    assert summary["rejected"] == 1

    db.refresh(q_event)
    assert q_event.status == "rejected"
    assert q_event.is_published is False
    assert q_event.validation_outcome == "rejected"
    assert q_event.recheck_attempts == 3
    assert q_event.next_recheck_at is None
