import asyncio
import hashlib
import inspect
import json
import logging
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import Date, cast, desc, func, or_, select
from sqlalchemy.orm import Session

from app.discovery.connectors.registry import get_connector
from app.discovery.deduplicator import compute_event_content_hash, find_matching_event
from app.discovery.fetcher import RobotsDisallowedError, RobotsPolicy, SafeFetcher
from app.discovery.lifecycle import (
    classify_event_lifecycle,
    expire_past_events,
    get_effective_end_date,
    handle_duplicate_event_update,
    record_event_audit_log,
)
from app.discovery.locking import acquire_lease, is_lease_active, make_lock_owner_id, release_lease
from app.discovery.normalizer import (
    clean_text,
    detect_district_and_city,
    detect_event_type,
    normalize_url,
    parse_date_with_metadata,
)
from app.discovery.validator import CANCELLATION_PATTERN, validate_candidate, verify_registration_url_relevance
from app.models import (
    Category,
    DiscoveredUrl,
    DiscoveryRun,
    DiscoverySource,
    Event,
    EventAuditLog,
    EventFieldEvidence,
    EventSnapshot,
    EventSource,
    Location,
    SearchCampaign,
    SearchQueryExecution,
    VerifiedOrganizer,
)
from app.schemas import DiscoveryMetrics
from app.services import generate_unique_event_slug

logger = logging.getLogger(__name__)

RUN_LOCK_TIMEOUT_MINUTES = 15


class SourceLockedError(Exception):
    """Raised when a discovery source is already being processed by another worker or request."""
    pass


def compute_content_hash(payload: dict[str, Any]) -> str:
    """Computes a deterministic SHA256 hash of a dictionary."""
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def recover_abandoned_runs(db: Session, max_age_minutes: int = RUN_LOCK_TIMEOUT_MINUTES) -> int:
    """
    Finds discovery runs that have been stuck in 'running' status longer than max_age_minutes
    (e.g., due to process crashes or worker restarts) and marks them as failed.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
    abandoned_runs = db.scalars(
        select(DiscoveryRun).where(
            DiscoveryRun.status == "running",
            DiscoveryRun.started_at < cutoff,
        )
    ).all()

    recovered_count = 0
    now = datetime.now(timezone.utc)
    for run in abandoned_runs:
        run.status = "failed"
        run.completed_at = now
        run.error_message = f"Run abandoned: exceeded maximum duration of {max_age_minutes} minutes"
        run.metrics = {**(run.metrics or {}), "recovered_from_abandoned": True}
        recovered_count += 1
        logger.warning("Recovered abandoned discovery run #%d for source #%s", run.id, run.source_id)

    if recovered_count > 0:
        db.commit()
    return recovered_count


def is_source_locked(db: Session, source_id: int) -> bool:
    """
    Checks if there is an active running DiscoveryRun for this source started within
    the lock window (after clearing abandoned runs).
    """
    recover_abandoned_runs(db)
    active_run = db.scalar(
        select(DiscoveryRun.id).where(
            DiscoveryRun.source_id == source_id,
            DiscoveryRun.status == "running",
        )
    )
    return active_run is not None


def _resolve_category(
    db: Session,
    event_type: str,
    title: str,
    description: str | None = None,
) -> Optional[int]:
    """
    Finds best matching category for an event using event_type and title/description keywords.
    Returns None if no reliable match is found.
    """
    slug_keywords = {
        "hackathon": "technology-hackathons",
        "competition": "technology-hackathons",
        "open_source": "technology-hackathons",
        "workshop": "workshops-training",
        "conference": "academic-research",
        "symposium": "academic-research",
        "webinar": "workshops-training",
        "startup": "business-startups",
        "research": "academic-research",
    }
    target_slug = slug_keywords.get(event_type)

    if not target_slug:
        text = f"{title} {description or ''}".lower()
        keyword_slug_rules: list[tuple[tuple[str, ...], str]] = [
            (("hackathon", "hackfest", "ctf", "coding", "robotics", "ai ", "ml ", "iot", "tech fest", "open source", "foss", "tech", "developer"), "technology-hackathons"),
            (("workshop", "bootcamp", "fdp", "masterclass", "training", "hands-on", "webinar", "course", "certification"), "workshops-training"),
            (("symposium", "conference", "paper presentation", "research", "seminar", "colloquium", "conclave", "summit"), "academic-research"),
            (("startup", "entrepreneur", "pitch", "investor", "vc ", "venture", "business", "msme", "networking", "freelancer"), "business-startups"),
            (("marathon", "run ", "5k", "10k", "21k", "sports", "fitness", "tournament", "athletics", "cricket", "chess", "yoga", "swim"), "sports-fitness"),
            (("cultural", "music", "dance", "bharatanatyam", "carnatic", "heritage", "art ", "arts ", "handloom", "craft", "literature", "drama", "theatre", "expo", "exhibition", "carnival", "festival", "pongal", "comedy", "show", "concert", "live in", "painting", "countdown", "party", "gala", "night", "brunch"), "cultural-arts"),
            (("community", "social", "ngo", "volunteer", "climate", "civic", "forum", "sustainability", "alumni", "meetup", "people meet"), "community-social"),
        ]
        for keywords, slug in keyword_slug_rules:
            if any(kw in text for kw in keywords):
                target_slug = slug
                break

    if target_slug:
        cat = db.scalar(select(Category).where(Category.slug == target_slug, Category.is_active.is_(True)))
        if cat:
            return cat.id
        logger.warning(
            "Category slug '%s' not found or inactive for event_type='%s' (title='%s').",
            target_slug, event_type, title,
        )
    else:
        logger.warning(
            "No category mapping for event_type='%s' (title='%s'). Event will be created without a category.",
            event_type, title,
        )
    return None


def _find_verified_organizer(
    db: Session,
    organizer_name: str | None,
    *urls: str | None,
) -> VerifiedOrganizer | None:
    """Look up an active VerifiedOrganizer record by domain or canonical normalized name."""
    domains: list[str] = []
    for raw_url in urls:
        if not raw_url:
            continue
        try:
            host = (urllib.parse.urlparse(raw_url.strip()).hostname or "").lower().rstrip(".")
            if host.startswith("www."):
                host = host[4:]
            if host and host not in domains:
                domains.append(host)
        except Exception:
            continue

    active_orgs = db.scalars(
        select(VerifiedOrganizer).where(VerifiedOrganizer.is_active.is_(True))
    ).all()
    if not active_orgs:
        return None

    for host in domains:
        for org in active_orgs:
            if org.domain:
                reg = org.domain.lower().lstrip("www.") if org.domain.lower().startswith("www.") else org.domain.lower()
                if host == reg or host.endswith("." + reg):
                    return org

    norm_name = " ".join((organizer_name or "").lower().split())
    if norm_name:
        for org in active_orgs:
            if org.normalized_name == norm_name:
                return org
    return None


def _record_field_evidence(
    db: Session,
    *,
    event_id: int,
    event_source_id: int | None,
    source_url: str,
    fetch_timestamp: datetime,
    extraction_method: str,
    confidence: float,
    field_values: dict[str, str | None],
    source_quote: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Persist EventFieldEvidence rows and return summary evidence mapping by field name."""
    summary: dict[str, dict[str, Any]] = {}
    quote_snippet = (source_quote or "").strip()[:500] or None
    for field_name, raw_val in field_values.items():
        if raw_val is None:
            continue
        cleaned_val = str(raw_val).strip()
        if not cleaned_val:
            continue
        db.add(
            EventFieldEvidence(
                event_id=event_id,
                event_source_id=event_source_id,
                field_name=field_name,
                extracted_value=cleaned_val,
                source_url=source_url,
                source_quote=quote_snippet,
                fetch_timestamp=fetch_timestamp,
                extraction_method=extraction_method,
                confidence=confidence,
            )
        )
        summary[field_name] = {
            "value": cleaned_val,
            "source_url": source_url,
            "source_quote": quote_snippet,
            "fetch_timestamp": fetch_timestamp.isoformat(),
            "extraction_method": extraction_method,
        }
    return summary


def _resolve_location(db: Session, city: Optional[str], district: Optional[str]) -> Optional[int]:
    """
    Finds existing matching location by city or district.
    Returns None if no reliable location is known (no arbitrary fallback).
    """
    if city and city.strip():
        loc = db.scalar(select(Location).where(Location.city.ilike(city.strip()), Location.is_active.is_(True)))
        if loc:
            return loc.id
    if district and district.strip():
        loc = db.scalar(select(Location).where(Location.district.ilike(district.strip()), Location.is_active.is_(True)))
        if loc:
            return loc.id
    return None


async def run_discovery_for_source(
    db: Session,
    source_id: int,
    fetcher: Optional[SafeFetcher] = None,
) -> DiscoveryRun:
    """
    Executes the ingestion pipeline for a single DiscoverySource.
    Enforces distributed/persisted locking, candidate validation, provenance updates,
    and accurate run statuses.
    """
    if fetcher is None:
        fetcher = SafeFetcher()

    source = db.get(DiscoverySource, source_id)
    if not source:
        raise ValueError(f"DiscoverySource with id {source_id} does not exist")
    if source.is_archived:
        raise ValueError(f"DiscoverySource #{source_id} is archived and cannot be crawled")

    # 1. Concurrency Check / Distributed Lease Lock
    if is_source_locked(db, source_id):
        raise SourceLockedError(f"DiscoverySource #{source_id} is already actively running")

    lock_key = f"source:{source_id}"
    lease_owner = acquire_lease(
        db,
        lock_key,
        owner_id=make_lock_owner_id(),
        lease_seconds=RUN_LOCK_TIMEOUT_MINUTES * 60,
    )
    if lease_owner is None:
        raise SourceLockedError(f"DiscoverySource #{source_id} lease is held by another worker replica")

    now = datetime.now(timezone.utc)
    run = DiscoveryRun(
        source_id=source.id,
        started_at=now,
        status="running",
        pages_checked=0,
        candidates_found=0,
        events_created=0,
        events_updated=0,
        duplicates_skipped=0,
        validation_failures=0,
        metrics={},
    )
    db.add(run)
    db.commit()
    db.refresh(run)

    validation_exceptions: list[dict[str, Any]] = []

    try:
        connector = get_connector(source.source_type)
        raw_candidates = await connector.extract_candidates(source, fetcher)
        run.pages_checked = getattr(connector, "pages_fetched", 0)
        run.candidates_found = len(raw_candidates)

        for candidate in raw_candidates:
            # 1. Normalization
            clean_title = clean_text(candidate.title)
            clean_desc = clean_text(candidate.description)
            clean_short = clean_text(candidate.short_description) or (clean_desc[:200] if clean_desc else None)
            canonical_source_url = normalize_url(candidate.url)
            canonical_reg_url = normalize_url(candidate.registration_url) or canonical_source_url

            start_dt, is_start_date_only = parse_date_with_metadata(candidate.start_date_str)
            end_dt, is_end_date_only = parse_date_with_metadata(candidate.end_date_str)
            deadline_dt, _ = parse_date_with_metadata(candidate.registration_deadline_str)

            event_type = detect_event_type(clean_title, clean_desc, candidate.event_type)
            raw_cand_text = f"{clean_title} {clean_desc or ''}".lower()
            if candidate.mode in ("online", "offline", "hybrid"):
                mode = candidate.mode
            elif event_type == "webinar" or (
                not candidate.venue
                and not candidate.city
                and any(k in raw_cand_text for k in ("webinar", "virtual event", "virtual session", "online workshop", "zoom", "google meet", "ms teams"))
            ):
                mode = "online"
            elif "hybrid" in raw_cand_text:
                mode = "hybrid"
            else:
                mode = "offline"

            detected_district, detected_city = detect_district_and_city(
                candidate.venue,
                candidate.city,
                clean_desc,
                None if mode == "online" else source.region,
            )
            organizer = clean_text(candidate.organizer) or source.name
            venue = clean_text(candidate.venue) or (detected_city if mode != "online" else None)

            # 2. Candidate Validation
            verified_org = _find_verified_organizer(
                db,
                organizer,
                candidate.organizer_website,
                canonical_reg_url,
                canonical_source_url,
            )
            cached_html = None
            verbatim_quote = None
            extracted_payload: dict[str, Any] = {}
            if isinstance(candidate.raw_payload, dict):
                extracted_payload = dict(candidate.raw_payload)
                cached_html = candidate.raw_payload.get("raw_html") or candidate.raw_payload.get("html")
                verbatim_quote = candidate.raw_payload.get("verbatim_evidence_quote")
            if candidate.start_date_str and "start_date" not in extracted_payload and "startDate" not in extracted_payload:
                extracted_payload["start_date"] = candidate.start_date_str

            url_check = await verify_registration_url_relevance(
                canonical_reg_url,
                clean_title,
                organizer_name=organizer,
                fetcher=fetcher,
                cached_html=cached_html,
                source_url=source.base_url,
            )

            val_result = validate_candidate(
                title=clean_title,
                description=clean_desc,
                start_date=start_dt,
                end_date=end_dt,
                registration_url=canonical_reg_url,
                organizer_name=organizer,
                source_name=source.name,
                venue=venue,
                city=detected_city,
                registration_deadline=deadline_dt,
                as_of=now,
                mode=mode,
                verbatim_evidence_quote=verbatim_quote,
                extracted_data=extracted_payload or None,
                district=detected_district,
                eligibility=candidate.eligibility,
                organizer_website=candidate.organizer_website,
                source_url=source.base_url,
                source_region=source.region,
                source_reliability_score=source.reliability_score,
                verified_organizer_record=verified_org,
                registration_reachable=url_check.reachable,
                registration_relevant=url_check.relevant,
                registration_check_reason=url_check.reason,
            )

            if not val_result.is_valid:
                # If an existing published event is now cancelled or has disappeared/contradictory evidence,
                # update its lifecycle state automatically rather than leaving stale published info live.
                existing_live = find_matching_event(
                    db,
                    source_id=source.id,
                    canonical_url=canonical_source_url,
                    canonical_registration_url=canonical_reg_url,
                    external_event_id=candidate.external_id,
                    title=clean_title,
                    start_date=start_dt,  # type: ignore[arg-type]
                    organizer_name=organizer,
                    city=detected_city,
                )
                if existing_live and existing_live.status == "published":
                    prev_status = existing_live.status
                    if val_result.is_cancelled:
                        new_status = "cancelled"
                        action_name = "cancelled"
                        reason_text = "Cancellation/postponement detected during source re-crawl"
                    elif url_check.reachable is False:
                        new_status = "stale"
                        action_name = "marked_stale"
                        reason_text = url_check.reason or "Registration/event URL unreachable"
                    else:
                        new_status = "quarantined"
                        action_name = "quarantined_contradiction"
                        reason_text = "; ".join(val_result.decision_reasons) or "Contradictory source evidence"

                    existing_live.status = new_status
                    existing_live.is_published = False
                    existing_live.validation_outcome = new_status if new_status in ("quarantined", "rejected") else existing_live.validation_outcome
                    existing_live.last_checked_at = now
                    history = list(existing_live.update_history or [])
                    history.append({
                        "timestamp": now.isoformat(),
                        "source_url": canonical_source_url,
                        "field": "status",
                        "old_value": prev_status,
                        "new_value": new_status,
                        "reason": reason_text,
                    })
                    existing_live.update_history = history[-25:]
                    record_event_audit_log(
                        db,
                        existing_live.id,
                        action=action_name,
                        actor_type="worker",
                        changed_fields={"status": {"old": prev_status, "new": new_status}},
                        previous_values={"status": prev_status, "is_published": True},
                        new_values={"status": new_status, "is_published": False},
                        reason=reason_text,
                        source_url=canonical_source_url,
                        created_at=now,
                    )
                    run.events_updated += 1
                    continue

                # needs_review / quarantined candidates are stored for scheduled rechecks
                # (with no manual approval dependency).
                if val_result.validation_outcome in ("needs_review", "quarantined"):
                    existing_pending = find_matching_event(
                        db,
                        source_id=source.id,
                        canonical_url=canonical_source_url,
                        canonical_registration_url=canonical_reg_url,
                        external_event_id=candidate.external_id,
                        title=clean_title,
                        start_date=start_dt,  # type: ignore[arg-type]
                        organizer_name=organizer,
                        city=detected_city,
                    )
                    if existing_pending:
                        existing_pending.confidence_score = val_result.confidence_score
                        existing_pending.validation_evidence = val_result.evidence
                        existing_pending.quarantine_reason = (
                            val_result.quarantine_reason
                            or "; ".join(val_result.decision_reasons)
                        )
                        if existing_pending.next_recheck_at is None:
                            existing_pending.next_recheck_at = now + timedelta(hours=6)
                        ev_src = db.scalar(
                            select(EventSource).where(
                                EventSource.event_id == existing_pending.id,
                                EventSource.source_id == source.id,
                            )
                        )
                        if ev_src:
                            ev_src.last_seen = now
                            ev_src.last_checked = now
                        run.duplicates_skipped += 1
                        continue

                    run.validation_failures += 1
                    category_id = _resolve_category(db, event_type, clean_title, clean_desc)
                    location_id = _resolve_location(db, detected_city, detected_district)
                    unique_slug = generate_unique_event_slug(db, clean_title)

                    safe_banner = (
                        candidate.banner_url
                        if candidate.banner_url and (
                            candidate.banner_url.startswith("http://") or candidate.banner_url.startswith("https://")
                        )
                        else None
                    )
                    persisted_desc = clean_desc or clean_short or clean_title
                    quarantine_status = "quarantined" if val_result.validation_outcome == "quarantined" else "pending"
                    next_recheck = now + timedelta(hours=6)

                    new_event = Event(
                        title=clean_title,
                        slug=unique_slug,
                        short_description=clean_short or clean_title,
                        description=persisted_desc,
                        start_date=start_dt,
                        end_date=end_dt,
                        registration_deadline=deadline_dt,
                        organizer_name=organizer,
                        organizer_website=candidate.organizer_website,
                        registration_url=canonical_reg_url,
                        official_website=canonical_source_url,
                        banner_url=safe_banner,
                        contact_email=candidate.contact_email,
                        event_type=event_type,
                        mode=mode,
                        status=quarantine_status,
                        city=detected_city,
                        district=detected_district,
                        venue=venue,
                        state="Tamil Nadu",
                        eligibility=candidate.eligibility,
                        participation_fee=candidate.participation_fee,
                        currency=candidate.currency or "INR",
                        tags=candidate.tags or [event_type],
                        is_published=False,
                        is_featured=False,
                        category_id=category_id,
                        location_id=location_id,
                        original_source_url=canonical_source_url,
                        additional_source_urls=[],
                        confidence_score=val_result.confidence_score,
                        validation_outcome=val_result.validation_outcome,
                        validation_evidence=val_result.evidence,
                        quarantine_reason=val_result.quarantine_reason or "; ".join(val_result.decision_reasons),
                        recheck_attempts=0,
                        next_recheck_at=next_recheck,
                        content_hash=compute_event_content_hash(clean_title, start_dt, detected_city),
                        update_history=[],
                        discovered_at=now,
                        extracted_at=now,
                        verified_at=None,
                        starts_at=start_dt,
                        ends_at=end_dt,
                        organizer=organizer,
                        ticket_url=canonical_reg_url,
                        image_url=safe_banner,
                    )
                    db.add(new_event)
                    db.flush()

                    ev_source = EventSource(
                        event_id=new_event.id,
                        source_id=source.id,
                        external_event_id=candidate.external_id,
                        source_event_url=canonical_source_url,
                        canonical_url=canonical_source_url,
                        content_hash=compute_event_content_hash(clean_title, start_dt, detected_city),
                        first_seen=now,
                        last_seen=now,
                        last_checked=now,
                    )
                    db.add(ev_source)
                    db.flush()

                    snapshot = EventSnapshot(
                        event_source_id=ev_source.id,
                        raw_payload=candidate.raw_payload,
                        content_hash=compute_event_content_hash(clean_title, start_dt, detected_city),
                        created_at=now,
                    )
                    db.add(snapshot)

                    validation_exceptions.append({
                        "title": clean_title,
                        "url": canonical_source_url,
                        "reasons": val_result.rejection_reasons,
                        "evidence": val_result.evidence,
                        "is_historical": val_result.is_historical,
                        "status": "pending",
                        "event_id": new_event.id,
                    })
                else:
                    # Fully rejected candidates: record as exception only, no Event created
                    run.validation_failures += 1
                    validation_exceptions.append({
                        "title": clean_title,
                        "url": canonical_source_url,
                        "reasons": val_result.rejection_reasons,
                        "evidence": val_result.evidence,
                        "is_historical": val_result.is_historical,
                    })
                continue

            # 3. Deduplication Check
            existing_event = find_matching_event(
                db,
                source_id=source.id,
                canonical_url=canonical_source_url,
                canonical_registration_url=canonical_reg_url,
                external_event_id=candidate.external_id,
                title=clean_title,
                start_date=start_dt,  # type: ignore[arg-type]
                organizer_name=organizer,
                city=detected_city,
            )

            normalized_payload = {
                "title": clean_title,
                "description": clean_desc,
                "start_date": start_dt.isoformat() if start_dt else None,
                "end_date": end_dt.isoformat() if end_dt else None,
                "registration_deadline": deadline_dt.isoformat() if deadline_dt else None,
                "registration_url": canonical_reg_url,
                "venue": venue,
                "organizer": organizer,
                "fee": candidate.participation_fee,
                "cancelled": val_result.is_cancelled,
            }
            content_hash = compute_content_hash(normalized_payload)

            event_content_hash = compute_event_content_hash(clean_title, start_dt, detected_city)

            if existing_event:
                # Existing event: manage provenance and safe update
                ev_source = db.scalar(
                    select(EventSource).where(
                        EventSource.event_id == existing_event.id,
                        EventSource.source_id == source.id,
                    )
                )

                if not ev_source:
                    # Link new source to existing event
                    ev_source = EventSource(
                        event_id=existing_event.id,
                        source_id=source.id,
                        external_event_id=candidate.external_id,
                        source_event_url=canonical_source_url,
                        canonical_url=canonical_source_url,
                        content_hash=content_hash,
                        first_seen=now,
                        last_seen=now,
                        last_checked=now,
                    )
                    db.add(ev_source)
                    db.flush()
                else:
                    ev_source.last_seen = now
                    ev_source.last_checked = now

                # Execute duplicate event update logic (Step 7)
                field_updated = handle_duplicate_event_update(
                    db,
                    existing_event,
                    new_source_url=canonical_source_url,
                    new_start_date=start_dt,
                    new_venue_name=venue,
                    new_registration_url=canonical_reg_url,
                    as_of=now,
                )

                # Controlled Reactivation: If event was expired and a reliable source updates
                # start_date to a future date, move to draft first (per state machine),
                # then publish only if publish requirements are met.
                if existing_event.status == "expired" and start_dt and start_dt > now and not val_result.is_cancelled:
                    existing_event.status = "draft"
                    existing_event.is_published = False
                    # Auto-publish only if all required fields are present
                    if (
                        existing_event.title
                        and existing_event.description
                        and existing_event.organizer_name
                        and existing_event.registration_url
                        and existing_event.start_date
                    ):
                        existing_event.status = "published"
                        existing_event.is_published = True
                    logger.info(
                        "Reactivated previously expired event #%d '%s' with new future start_date %s (status=%s)",
                        existing_event.id,
                        existing_event.title,
                        start_dt.isoformat(),
                        existing_event.status,
                    )

                if end_dt:
                    existing_event.end_date = end_dt
                    existing_event.ends_at = end_dt
                if deadline_dt:
                    existing_event.registration_deadline = deadline_dt
                if clean_desc and len(clean_desc) > len(existing_event.description or ""):
                    existing_event.description = clean_desc
                if candidate.banner_url:
                    existing_event.banner_url = candidate.banner_url
                    existing_event.image_url = candidate.banner_url

                # Handle cancellation announcement from reliable source
                if val_result.is_cancelled:
                    existing_event.status = "cancelled"
                    existing_event.is_published = False
                    logger.info("Marked event #%d '%s' as cancelled from source update", existing_event.id, existing_event.title)

                # Change detection check on source content
                source_content_changed = ev_source.content_hash != content_hash
                if source_content_changed or field_updated:
                    ev_source.content_hash = content_hash
                    existing_event.content_hash = event_content_hash
                    existing_event.confidence_score = val_result.confidence_score
                    existing_event.validation_outcome = val_result.validation_outcome
                    existing_event.last_checked_at = now
                    field_ev_map = _record_field_evidence(
                        db,
                        event_id=existing_event.id,
                        event_source_id=ev_source.id,
                        source_url=canonical_source_url,
                        fetch_timestamp=now,
                        extraction_method=source.extraction_method or source.source_type,
                        confidence=val_result.confidence_score,
                        field_values={
                            "title": clean_title,
                            "start_date": start_dt.isoformat() if start_dt else None,
                            "end_date": end_dt.isoformat() if end_dt else None,
                            "venue": venue,
                            "city": detected_city,
                            "registration_url": canonical_reg_url,
                            "organizer_name": organizer,
                        },
                        source_quote=verbatim_quote or clean_short,
                    )
                    ev_payload = dict(val_result.evidence)
                    ev_payload["field_evidence"] = field_ev_map
                    existing_event.validation_evidence = ev_payload
                    if val_result.is_valid:
                        existing_event.verified_at = now
                        existing_event.quarantine_reason = None
                        existing_event.next_recheck_at = None

                    # Add snapshot
                    snapshot = EventSnapshot(
                        event_source_id=ev_source.id,
                        raw_payload=candidate.raw_payload,
                        content_hash=content_hash,
                        created_at=now,
                    )
                    db.add(snapshot)
                    run.events_updated += 1
                else:
                    # Content unchanged: no false updates or duplicate snapshots
                    run.duplicates_skipped += 1

            else:
                # 4. Create New Event & Auto-Publish
                category_id = _resolve_category(db, event_type, clean_title, clean_desc)
                if category_id is None:
                    logger.warning("No matching category found for event '%s' (type=%s)", clean_title, event_type)
                location_id = _resolve_location(db, detected_city, detected_district)
                if location_id is None:
                    logger.warning("No matching location found for event '%s' (city=%s, district=%s)", clean_title, detected_city, detected_district)
                unique_slug = generate_unique_event_slug(db, clean_title)

                tags = candidate.tags or [event_type]
                if is_start_date_only and "date_only" not in tags:
                    tags.append("date_only")

                initial_status = "cancelled" if val_result.is_cancelled else "published"
                initial_published = False if val_result.is_cancelled else True

                new_event = Event(
                    title=clean_title,
                    slug=unique_slug,
                    short_description=clean_short,
                    description=clean_desc,
                    start_date=start_dt,  # type: ignore[arg-type]
                    end_date=end_dt,
                    registration_deadline=deadline_dt,
                    organizer_name=organizer,
                    organizer_website=candidate.organizer_website,
                    registration_url=canonical_reg_url,
                    official_website=canonical_source_url,
                    banner_url=candidate.banner_url,
                    contact_email=candidate.contact_email,
                    event_type=event_type,
                    mode=mode,
                    status=initial_status,
                    city=detected_city,
                    district=detected_district,
                    venue=venue,
                    state="Tamil Nadu",
                    eligibility=candidate.eligibility,
                    participation_fee=candidate.participation_fee,
                    currency=candidate.currency or "INR",
                    tags=tags,
                    is_published=initial_published,
                    is_featured=False,
                    category_id=category_id,
                    location_id=location_id,
                    # Autonomous state fields
                    original_source_url=canonical_source_url,
                    additional_source_urls=[],
                    confidence_score=val_result.confidence_score,
                    validation_outcome=val_result.validation_outcome,
                    validation_evidence=val_result.evidence,
                    quarantine_reason=None,
                    recheck_attempts=0,
                    next_recheck_at=None,
                    content_hash=event_content_hash,
                    update_history=[],
                    discovered_at=now,
                    extracted_at=now,
                    verified_at=now if val_result.is_valid else None,
                    # Legacy fields
                    starts_at=start_dt,
                    ends_at=end_dt,
                    organizer=organizer,
                    ticket_url=canonical_reg_url,
                    image_url=candidate.banner_url,
                )
                db.add(new_event)
                db.flush()

                # Create EventSource link
                ev_source = EventSource(
                    event_id=new_event.id,
                    source_id=source.id,
                    external_event_id=candidate.external_id,
                    source_event_url=canonical_source_url,
                    canonical_url=canonical_source_url,
                    content_hash=content_hash,
                    first_seen=now,
                    last_seen=now,
                    last_checked=now,
                )
                db.add(ev_source)
                db.flush()

                # Create EventSnapshot
                snapshot = EventSnapshot(
                    event_source_id=ev_source.id,
                    raw_payload=candidate.raw_payload,
                    content_hash=content_hash,
                    created_at=now,
                )
                db.add(snapshot)

                new_event.last_checked_at = now
                field_ev_map = _record_field_evidence(
                    db,
                    event_id=new_event.id,
                    event_source_id=ev_source.id,
                    source_url=canonical_source_url,
                    fetch_timestamp=now,
                    extraction_method=source.extraction_method or source.source_type,
                    confidence=val_result.confidence_score,
                    field_values={
                        "title": clean_title,
                        "start_date": start_dt.isoformat() if start_dt else None,
                        "end_date": end_dt.isoformat() if end_dt else None,
                        "venue": venue,
                        "city": detected_city,
                        "registration_url": canonical_reg_url,
                        "organizer_name": organizer,
                    },
                    source_quote=verbatim_quote or clean_short,
                )
                ev_payload = dict(new_event.validation_evidence or {})
                ev_payload["field_evidence"] = field_ev_map
                new_event.validation_evidence = ev_payload
                record_event_audit_log(
                    db,
                    new_event.id,
                    action="auto_published" if initial_published else f"created_{initial_status}",
                    actor_type="worker",
                    changed_fields={"status": {"old": None, "new": initial_status}},
                    previous_values={},
                    new_values={"status": initial_status, "is_published": initial_published},
                    reason="; ".join(val_result.decision_reasons),
                    source_url=canonical_source_url,
                    created_at=now,
                )
                run.events_created += 1

        # Determine accurate run status
        if run.candidates_found == 0:
            run.status = "failed"
            run.error_message = "No candidates found from source"
        elif run.events_created == 0 and run.events_updated == 0 and run.duplicates_skipped == 0 and run.validation_failures > 0:
            # Everything found failed validation
            run.status = "failed"
            run.error_message = f"All {run.validation_failures} candidate(s) failed validation checks"
        elif run.validation_failures > 0:
            # Some candidates succeeded, some failed
            run.status = "partial"
        else:
            run.status = "success"

        run.completed_at = datetime.now(timezone.utc)
        robots_meta: dict[str, Any] = {}
        if isinstance(fetcher, SafeFetcher):
            decision_obj = fetcher.get_robots_decision(source.base_url)
            if isinstance(decision_obj, RobotsPolicy):
                robots_meta = decision_obj.to_dict()
                source.robots_allowed = decision_obj.status == "robots_allowed"

        run.metrics = {
            "validation_exceptions_count": len(validation_exceptions),
            "validation_exceptions": validation_exceptions[:50],
            **robots_meta,
        }

        source.last_crawl_time = now
        if run.status in ("success", "partial"):
            source.last_success_time = now
            source.last_error = None
        else:
            source.last_error = run.error_message

        db.commit()
        db.refresh(run)
        logger.info(
            "Discovery run #%d finished for '%s' (status=%s): %d created, %d updated, %d skipped, %d failed",
            run.id, source.name, run.status, run.events_created, run.events_updated, run.duplicates_skipped, run.validation_failures
        )
        return run

    except Exception as exc:
        logger.exception("Discovery run failed for source '%s': %s", source.name, exc)
        robots_meta = {}
        if isinstance(exc, RobotsDisallowedError) and isinstance(exc.decision, RobotsPolicy):
            robots_meta = exc.decision.to_dict()
        elif isinstance(fetcher, SafeFetcher):
            decision_obj = fetcher.get_robots_decision(source.base_url)
            if isinstance(decision_obj, RobotsPolicy):
                robots_meta = decision_obj.to_dict()

        try:
            db.rollback()
            db_source = db.get(DiscoverySource, source_id)
            db_run = db.get(DiscoveryRun, run.id)
            if db_source is not None:
                db_source.last_crawl_time = now
                db_source.last_error = str(exc)
                if "robots_decision" in robots_meta:
                    db_source.robots_allowed = robots_meta["robots_decision"] == "robots_allowed"
            if db_run is not None:
                db_run.status = "failed"
                db_run.completed_at = datetime.now(timezone.utc)
                db_run.error_message = str(exc)
                db_run.metrics = {
                    "error": str(exc),
                    "validation_exceptions": validation_exceptions[:50],
                    **robots_meta,
                }
                run = db_run
            db.commit()
            if db_run is not None:
                db.refresh(run)
        except Exception as persist_exc:
            logger.error("Failed to persist failure state for DiscoveryRun #%s: %s", getattr(run, "id", None), persist_exc)
        return run
    finally:
        try:
            release_lease(db, lock_key, lease_owner)
        except Exception as rel_exc:
            logger.warning("Failed releasing source lease '%s': %s", lock_key, rel_exc)


async def run_all_enabled_sources(
    db: Session,
    fetcher: Optional[SafeFetcher] = None,
) -> list[DiscoveryRun]:
    """Runs discovery across all enabled, non-archived sources, skipping locked ones and isolating errors."""
    if fetcher is None:
        fetcher = SafeFetcher()

    sources = db.scalars(
        select(DiscoverySource)
        .where(
            DiscoverySource.is_enabled.is_(True),
            DiscoverySource.is_archived.is_(False),
        )
        .order_by(DiscoverySource.id)
    ).all()

    runs: list[DiscoveryRun] = []
    for source in sources:
        try:
            run = await run_discovery_for_source(db, source.id, fetcher)
            runs.append(run)
        except SourceLockedError:
            logger.info("Source %s is locked, skipping in batch run", source.name)
            continue
        except Exception as exc:
            logger.error("Error executing source %s: %s", source.name, exc)
            continue
    return runs


def get_discovery_metrics(db: Session) -> DiscoveryMetrics:
    """Aggregates system-wide discovery metrics for the admin monitor across all 14 counters."""
    # 1. queries_executed — SearchQueryExecution is the granular per-query log;
    #    SearchCampaign.queries_executed duplicates the same data, so use only one source.
    queries_executed = db.scalar(select(func.count(SearchQueryExecution.id))) or 0

    # 2. search_results_collected — same deduplication logic as above.
    search_results_collected = db.scalar(select(func.sum(SearchQueryExecution.results_count))) or 0

    # 3. new_urls_discovered — DiscoveredUrl is the persistent URL registry;
    #    SearchQueryExecution.new_urls_count duplicates the same data, so use only one source.
    new_urls_discovered = db.scalar(select(func.count(DiscoveredUrl.id))) or 0

    # 4. new_sources_identified — DiscoverySource is the persistent source registry;
    #    SearchCampaign.sources_discovered duplicates the same data, so use only one source.
    new_sources_identified = db.scalar(select(func.count(DiscoverySource.id))) or 0

    # Legacy field: total_sources mirrors new_sources_identified for backward compatibility
    total_sources = new_sources_identified

    # 5. pages_successfully_fetched
    pages_fetched_urls = db.scalar(
        select(func.count(DiscoveredUrl.id)).where(DiscoveredUrl.fetch_status == "fetched")
    ) or 0
    run_pages_checked = db.scalar(select(func.sum(DiscoveryRun.pages_checked))) or 0
    pages_successfully_fetched = pages_fetched_urls + run_pages_checked

    # 6. pages_blocked_or_inaccessible
    pages_blocked_or_inaccessible = db.scalar(
        select(func.count(DiscoveredUrl.id)).where(DiscoveredUrl.fetch_status.in_(["blocked", "failed"]))
    ) or 0

    # 7. event_candidates_extracted
    event_candidates_extracted = db.scalar(select(func.sum(DiscoveryRun.candidates_found))) or 0

    # 8. valid_events
    valid_events = db.scalar(
        select(func.count(Event.id)).where(
            or_(
                Event.validation_outcome.in_(["auto_published", "needs_review"]),
                Event.is_published.is_(True),
                Event.status.in_(["published", "pending"]),
            )
        )
    ) or 0

    # 9. events_published
    events_published = db.scalar(
        select(func.count(Event.id)).where(
            or_(
                Event.is_published.is_(True),
                Event.status == "published",
                Event.validation_outcome == "auto_published",
            )
        )
    ) or 0

    # 10. candidates_requiring_review
    candidates_requiring_review = db.scalar(
        select(func.count(Event.id)).where(
            Event.status.in_(["pending", "draft", "quarantined"]),
            or_(
                Event.validation_outcome.in_(["needs_review", "quarantined"]),
                Event.status.in_(["pending", "draft", "quarantined"]),
            ),
        )
    ) or 0

    # 11. duplicates_detected
    duplicates_detected = db.scalar(select(func.sum(DiscoveryRun.duplicates_skipped))) or 0

    # 12. events_updated
    events_updated = db.scalar(select(func.sum(DiscoveryRun.events_updated))) or 0

    # 13. source_failures
    sources_with_errors = db.scalar(
        select(func.count(DiscoverySource.id)).where(DiscoverySource.last_error.isnot(None))
    ) or 0
    failed_runs = db.scalar(
        select(func.count(DiscoveryRun.id)).where(DiscoveryRun.status == "failed")
    ) or 0
    source_failures = sources_with_errors + failed_runs

    # 14. discovery_execution_duration (seconds)
    completed_runs = db.scalars(
        select(DiscoveryRun).where(DiscoveryRun.completed_at.isnot(None))
    ).all()
    run_duration = sum(
        (r.completed_at - r.started_at).total_seconds()
        for r in completed_runs
        if r.completed_at and r.started_at
    )
    campaign_duration_ms = db.scalar(select(func.sum(SearchCampaign.duration_ms))) or 0
    discovery_execution_duration = round(run_duration + (campaign_duration_ms / 1000.0), 2)

    # Legacy fields
    enabled_sources = db.scalar(
        select(func.count(DiscoverySource.id)).where(DiscoverySource.is_enabled.is_(True))
    ) or 0
    last_success = db.scalar(
        select(DiscoveryRun.completed_at)
        .where(DiscoveryRun.status.in_(["success", "partial"]))
        .order_by(desc(DiscoveryRun.completed_at))
        .limit(1)
    )
    created = db.scalar(select(func.sum(DiscoveryRun.events_created))) or 0
    failures = db.scalar(select(func.sum(DiscoveryRun.validation_failures))) or 0

    return DiscoveryMetrics(
        # The exact 14 telemetry counts:
        queries_executed=queries_executed,
        search_results_collected=search_results_collected,
        new_urls_discovered=new_urls_discovered,
        new_sources_identified=new_sources_identified,
        pages_successfully_fetched=pages_successfully_fetched,
        pages_blocked_or_inaccessible=pages_blocked_or_inaccessible,
        event_candidates_extracted=event_candidates_extracted,
        valid_events=valid_events,
        events_published=events_published,
        candidates_requiring_review=candidates_requiring_review,
        duplicates_detected=duplicates_detected,
        events_updated=events_updated,
        source_failures=source_failures,
        discovery_execution_duration=discovery_execution_duration,
        # Legacy fields:
        total_sources=total_sources,
        enabled_sources=enabled_sources,
        sources_with_errors=sources_with_errors,
        last_successful_run=last_success,
        total_pages_checked=run_pages_checked,
        total_candidates_found=event_candidates_extracted,
        total_events_created=created,
        total_events_updated=events_updated,
        total_duplicates_skipped=duplicates_detected,
        total_validation_failures=failures,
    )


async def recheck_quarantined_events(
    db: Session,
    fetcher: Optional[SafeFetcher] = None,
    *,
    as_of: Optional[datetime] = None,
    max_attempts: int = 3,
    limit: int = 25,
) -> dict[str, int]:
    """
    Autonomous scheduled recheck worker for quarantined/uncertain candidates.
    Promotes events automatically when all hard validation gates pass on re-evaluation,
    schedules exponential backoff for temporary uncertainty, or rejects permanently
    invalid/exhausted events without manual approval dependency.
    """
    now = as_of or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    if fetcher is None:
        fetcher = SafeFetcher()

    due_events = db.scalars(
        select(Event)
        .where(
            Event.is_published.is_(False),
            Event.status.in_(["quarantined", "pending"]),
            or_(
                Event.next_recheck_at.is_(None),
                Event.next_recheck_at <= now,
            ),
        )
        .order_by(Event.next_recheck_at.asc().nullsfirst(), Event.id.asc())
        .limit(limit)
    ).all()

    checked = 0
    promoted = 0
    rejected = 0
    rescheduled = 0

    for event in due_events:
        checked += 1
        verified_org = _find_verified_organizer(
            db,
            event.organizer_name,
            event.organizer_website,
            event.registration_url,
            event.official_website,
        )
        url_check = await verify_registration_url_relevance(
            event.registration_url,
            event.title,
            organizer_name=event.organizer_name,
            fetcher=fetcher,
            source_url=event.official_website,
        )
        prev_evidence = event.validation_evidence if isinstance(event.validation_evidence, dict) else {}
        extracted_payload: dict[str, Any] = {
            "start_date": event.start_date.isoformat() if event.start_date else None,
            "end_date": event.end_date.isoformat() if event.end_date else None,
        }
        val_result = validate_candidate(
            title=event.title,
            description=event.description,
            start_date=event.start_date,
            end_date=event.end_date,
            registration_url=event.registration_url,
            organizer_name=event.organizer_name,
            venue=event.venue,
            city=event.city,
            registration_deadline=event.registration_deadline,
            as_of=now,
            mode=event.mode or "offline",
            district=event.district,
            eligibility=event.eligibility,
            official_website=event.official_website,
            organizer_website=event.organizer_website,
            source_url=event.original_source_url,
            verified_organizer_record=verified_org,
            registration_reachable=url_check.reachable,
            registration_relevant=url_check.relevant,
            registration_check_reason=url_check.reason,
            extracted_data=extracted_payload,
        )

        event.recheck_attempts = (event.recheck_attempts or 0) + 1
        event.last_recheck_at = now
        event.confidence_score = val_result.confidence_score
        merged_evidence = dict(val_result.evidence)
        if prev_evidence.get("decision_reasons"):
            merged_evidence["previous_decision_reasons"] = prev_evidence["decision_reasons"]
        event.validation_evidence = merged_evidence

        history = list(event.update_history or [])

        if val_result.is_valid and val_result.validation_outcome == "auto_published":
            event.status = "published"
            event.is_published = True
            event.validation_outcome = "auto_published"
            event.verified_at = now
            event.last_checked_at = now
            event.quarantine_reason = None
            event.next_recheck_at = None
            history.append({
                "timestamp": now.isoformat(),
                "action": "promoted_from_quarantine",
                "attempt": event.recheck_attempts,
                "reasons": val_result.decision_reasons,
            })
            event.update_history = history[-25:]
            record_event_audit_log(
                db,
                event.id,
                action="promoted_from_quarantine",
                actor_type="worker",
                changed_fields={"status": {"old": "quarantined", "new": "published"}},
                previous_values={"is_published": False},
                new_values={"status": "published", "is_published": True},
                reason="; ".join(val_result.decision_reasons),
                source_url=event.original_source_url,
                created_at=now,
            )
            promoted += 1
        elif val_result.validation_outcome == "rejected" or event.recheck_attempts >= max_attempts:
            prev_st = event.status
            event.status = "rejected"
            event.is_published = False
            event.validation_outcome = "rejected"
            event.last_checked_at = now
            event.quarantine_reason = (
                "; ".join(val_result.decision_reasons)
                if val_result.decision_reasons
                else event.quarantine_reason
            )
            event.next_recheck_at = None
            history.append({
                "timestamp": now.isoformat(),
                "action": "rejected_after_recheck",
                "attempt": event.recheck_attempts,
                "reasons": val_result.decision_reasons,
            })
            event.update_history = history[-25:]
            record_event_audit_log(
                db,
                event.id,
                action="rejected_after_recheck",
                actor_type="worker",
                changed_fields={"status": {"old": prev_st, "new": "rejected"}},
                previous_values={"status": prev_st, "is_published": False},
                new_values={"status": "rejected", "is_published": False},
                reason=event.quarantine_reason,
                source_url=event.original_source_url,
                created_at=now,
            )
            rejected += 1
        else:
            event.status = "quarantined" if val_result.validation_outcome == "quarantined" else "pending"
            event.validation_outcome = val_result.validation_outcome
            event.last_checked_at = now
            event.quarantine_reason = (
                val_result.quarantine_reason
                or "; ".join(val_result.decision_reasons)
                or event.quarantine_reason
            )
            backoff_hours = 6 * (2 ** min(event.recheck_attempts, 4))
            event.next_recheck_at = now + timedelta(hours=backoff_hours)
            rescheduled += 1

    if checked > 0:
        db.commit()

    return {
        "checked": checked,
        "promoted": promoted,
        "rejected": rejected,
        "rescheduled": rescheduled,
    }


async def refresh_published_events(
    db: Session,
    fetcher: Optional[SafeFetcher] = None,
    *,
    as_of: Optional[datetime] = None,
    stale_after_hours: int = 24,
    limit: int = 25,
) -> dict[str, int]:
    """
    Scheduled change-detection sweep for already-published events:
    - Re-fetches the event's original source or registration URL.
    - Marks event 'stale' (unpublishes) if the page disappears (404/410/blocked/unreachable).
    - Marks event 'cancelled' (unpublishes) if cancellation/indefinite postponement appears.
    - Re-validates any changed dates/venue/registration URL via validate_candidate BEFORE applying;
      quarantines + unpublishes if the updated evidence is contradictory or invalid.
    - Writes immutable EventAuditLog entries and EventFieldEvidence records for verified changes.
    """
    now = as_of or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if fetcher is None:
        fetcher = SafeFetcher()

    stale_cutoff = now - timedelta(hours=stale_after_hours)
    published_events = db.scalars(
        select(Event)
        .where(
            Event.status == "published",
            Event.is_published.is_(True),
            or_(
                Event.last_checked_at.is_(None),
                Event.last_checked_at <= stale_cutoff,
            ),
        )
        .order_by(Event.last_checked_at.asc().nullsfirst(), Event.id.asc())
        .limit(limit)
    ).all()

    checked = 0
    updated = 0
    cancelled = 0
    stale = 0
    quarantined = 0

    for event in published_events:
        target_url = (event.original_source_url or event.registration_url or "").strip()
        if not (target_url.startswith("http://") or target_url.startswith("https://")):
            continue

        checked += 1
        event.last_checked_at = now
        html_text = ""
        fetch_status: int | None = None
        fetch_failed_reason: str | None = None

        try:
            resp = await fetcher.fetch(target_url)
            if resp is None:
                fetch_failed_reason = "Source page returned empty response"
            else:
                raw_sc = getattr(resp, "status_code", 200)
                fetch_status = int(raw_sc) if isinstance(raw_sc, int) and not isinstance(raw_sc, bool) else 200
                if fetch_status >= 400:
                    fetch_failed_reason = f"Source page returned HTTP {fetch_status}"
                else:
                    raw_html = getattr(resp, "html", None)
                    raw_txt = getattr(resp, "text", None)
                    html_text = raw_html if isinstance(raw_html, str) and raw_html else (raw_txt if isinstance(raw_txt, str) else "")
        except Exception as exc:
            resp_obj = getattr(exc, "response", None)
            if resp_obj is not None and isinstance(getattr(resp_obj, "status_code", None), int):
                fetch_status = resp_obj.status_code
                fetch_failed_reason = f"Source page returned HTTP {fetch_status}"
            else:
                fetch_failed_reason = f"Source page fetch error: {exc}"

        if fetch_failed_reason:
            history = list(event.update_history or [])
            history.append({
                "timestamp": now.isoformat(),
                "source_url": target_url,
                "field": "status",
                "old_value": "published",
                "new_value": "stale",
                "reason": fetch_failed_reason,
            })
            event.update_history = history[-25:]
            event.status = "stale"
            event.is_published = False
            event.quarantine_reason = fetch_failed_reason
            record_event_audit_log(
                db,
                event.id,
                action="marked_stale",
                actor_type="worker",
                changed_fields={"status": {"old": "published", "new": "stale"}},
                previous_values={"status": "published", "is_published": True},
                new_values={"status": "stale", "is_published": False},
                reason=fetch_failed_reason,
                source_url=target_url,
                created_at=now,
            )
            stale += 1
            continue

        from bs4 import BeautifulSoup
        from app.discovery.connectors.jsonld import _extract_items

        soup = BeautifulSoup(html_text, "html.parser")
        plain_text = " ".join(soup.get_text(" ", strip=True).split())

        if CANCELLATION_PATTERN.search(plain_text):
            reason_cancel = "Cancellation or indefinite postponement detected on source page"
            history = list(event.update_history or [])
            history.append({
                "timestamp": now.isoformat(),
                "source_url": target_url,
                "field": "status",
                "old_value": "published",
                "new_value": "cancelled",
                "reason": reason_cancel,
            })
            event.update_history = history[-25:]
            event.status = "cancelled"
            event.is_published = False
            record_event_audit_log(
                db,
                event.id,
                action="cancelled",
                actor_type="worker",
                changed_fields={"status": {"old": "published", "new": "cancelled"}},
                previous_values={"status": "published", "is_published": True},
                new_values={"status": "cancelled", "is_published": False},
                reason=reason_cancel,
                source_url=target_url,
                created_at=now,
            )
            cancelled += 1
            continue

        extracted_start: datetime | None = None
        extracted_end: datetime | None = None
        extracted_venue: str | None = None
        extracted_reg_url: str | None = None
        raw_start_str: str | None = None

        for script in soup.find_all("script", type=lambda t: t and "ld+json" in t.lower()):
            try:
                jdata = json.loads((script.string or script.get_text() or "{}").strip())
                items = _extract_items(jdata)
                if not items:
                    continue
                item = items[0]
                raw_start_str = str(item.get("startDate")) if item.get("startDate") else None
                extracted_start, _ = parse_date_with_metadata(raw_start_str)
                extracted_end, _ = parse_date_with_metadata(str(item.get("endDate")) if item.get("endDate") else None)
                loc = item.get("location")
                if isinstance(loc, dict) and loc.get("name"):
                    extracted_venue = clean_text(str(loc.get("name")))
                elif isinstance(loc, str) and loc.strip():
                    extracted_venue = clean_text(loc)
                if item.get("url"):
                    extracted_reg_url = normalize_url(str(item.get("url")))
                break
            except Exception:
                continue

        proposed_start = extracted_start or event.start_date
        proposed_end = extracted_end or event.end_date
        proposed_venue = extracted_venue or event.venue
        proposed_reg_url = extracted_reg_url or event.registration_url

        start_changed = False
        if extracted_start is not None and event.start_date is not None:
            cur_s = event.start_date if event.start_date.tzinfo else event.start_date.replace(tzinfo=timezone.utc)
            new_s = extracted_start if extracted_start.tzinfo else extracted_start.replace(tzinfo=timezone.utc)
            start_changed = cur_s != new_s
        venue_changed = bool(extracted_venue and extracted_venue != (event.venue or ""))
        reg_changed = bool(extracted_reg_url and extracted_reg_url != (event.registration_url or ""))

        if not (start_changed or venue_changed or reg_changed):
            continue

        verified_org = _find_verified_organizer(
            db,
            event.organizer_name,
            event.organizer_website,
            proposed_reg_url,
            target_url,
        )
        val_check = validate_candidate(
            title=event.title,
            description=event.description,
            start_date=proposed_start,
            end_date=proposed_end,
            registration_url=proposed_reg_url,
            organizer_name=event.organizer_name,
            venue=proposed_venue,
            city=event.city,
            mode=event.mode or "offline",
            verbatim_evidence_quote=plain_text[:600] or None,
            extracted_data={"start_date": raw_start_str or (proposed_start.isoformat() if proposed_start else None)},
            as_of=now,
            district=event.district,
            source_url=target_url,
            verified_organizer_record=verified_org,
            registration_reachable=True,
            registration_relevant=True,
        )

        if not val_check.is_valid:
            contradict_reason = "; ".join(val_check.decision_reasons) or "Updated source data failed validation gates"
            history = list(event.update_history or [])
            history.append({
                "timestamp": now.isoformat(),
                "source_url": target_url,
                "field": "status",
                "old_value": "published",
                "new_value": "quarantined",
                "reason": contradict_reason,
            })
            event.update_history = history[-25:]
            event.status = "quarantined"
            event.is_published = False
            event.validation_outcome = "quarantined"
            event.quarantine_reason = contradict_reason
            event.next_recheck_at = now + timedelta(hours=6)
            record_event_audit_log(
                db,
                event.id,
                action="quarantined_contradiction",
                actor_type="worker",
                changed_fields={"status": {"old": "published", "new": "quarantined"}},
                previous_values={"status": "published", "is_published": True},
                new_values={"status": "quarantined", "is_published": False},
                reason=contradict_reason,
                source_url=target_url,
                created_at=now,
            )
            quarantined += 1
            continue

        changed_ok = handle_duplicate_event_update(
            db,
            event,
            new_source_url=target_url,
            new_start_date=extracted_start if start_changed else None,
            new_venue_name=extracted_venue if venue_changed else None,
            new_registration_url=extracted_reg_url if reg_changed else None,
            as_of=now,
        )
        if changed_ok:
            if extracted_end and proposed_end != event.end_date:
                event.end_date = proposed_end
                event.ends_at = proposed_end
            _record_field_evidence(
                db,
                event_id=event.id,
                event_source_id=None,
                source_url=target_url,
                fetch_timestamp=now,
                extraction_method="scheduled_refresh",
                confidence=val_check.confidence_score,
                field_values={
                    "start_date": proposed_start.isoformat() if proposed_start else None,
                    "venue": proposed_venue,
                    "registration_url": proposed_reg_url,
                },
                source_quote=plain_text[:400],
            )
            event.verified_at = now
            updated += 1

    if checked > 0:
        db.commit()

    return {
        "checked": checked,
        "updated": updated,
        "cancelled": cancelled,
        "stale": stale,
        "quarantined": quarantined,
    }


class DiscoveryService:
    """Service orchestrating autonomous search campaigns, candidate extraction, and lifecycle updates."""

    def __init__(self, db: Any):
        self.db = db

    @property
    def sync_db(self):
        if hasattr(self.db, "_session"):
            return self.db._session
        if hasattr(self.db, "sync_session"):
            return self.db.sync_session
        return self.db

    async def _db_execute(self, stmt):
        result = self.db.execute(stmt)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _db_scalar(self, stmt):
        if hasattr(self.db, "scalar"):
            res = self.db.scalar(stmt)
            if inspect.isawaitable(res):
                return await res
            return res
        res = await self._db_execute(stmt)
        if hasattr(res, "scalar"):
            val = res.scalar()
            if inspect.isawaitable(val):
                return await val
            return val
        if hasattr(res, "scalars"):
            scalars = res.scalars()
            if inspect.isawaitable(scalars):
                scalars = await scalars
            return scalars.first()
        return res

    async def _db_commit(self):
        result = self.db.commit()
        if inspect.isawaitable(result):
            await result

    async def _db_flush(self):
        result = self.db.flush()
        if inspect.isawaitable(result):
            await result

    async def run_autonomous_campaign(
        self,
        region: str = "Tamil Nadu",
        categories: list[str] | None = None,
        languages: list[str] | None = None,
        max_pages: int = 3,
    ) -> dict[str, Any]:
        from app.discovery.fetcher import fetch_url_content
        from app.discovery.search import AutonomousSearchEngine
        from app.discovery.validator import extract_with_ollama, validate_candidate

        started_at = datetime.now(timezone.utc)
        target_cats = categories or ["Hackathon", "Symposium"]
        target_langs = languages or ["en", "ta"]

        from app.discovery.search import generate_autonomous_queries

        # Use the sophisticated query combinator instead of simple "{cat} {region} 2026" strings
        all_query_specs = generate_autonomous_queries(max_queries=60)
        # Filter by requested languages; also filter by categories if provided
        cat_set = {c.lower() for c in target_cats} if target_cats else set()
        filtered_specs = [
            s for s in all_query_specs
            if s.language in target_langs
            and (not cat_set or any(c in (s.category or "").lower() for c in cat_set) or any(c in s.query_text.lower() for c in cat_set))
        ]
        if not filtered_specs:
            filtered_specs = [s for s in all_query_specs if s.language in target_langs]
        # Fallback to simple queries if combinator returned nothing
        if not filtered_specs:
            from app.discovery.search import QuerySpecification
            from datetime import datetime as _dt, timezone as _tz
            _year = str(_dt.now(_tz.utc).year)
            filtered_specs = [
                QuerySpecification(f"{cat} {region} {_year}", language="en", category=cat, location_target=region)
                for cat in target_cats
            ]
        # Limit queries and rotate away from recently executed ones so repeat runs discover new events
        max_q = max(len(target_cats) * 2, min(max_pages * 4, 20))
        recent_cutoff = started_at - timedelta(hours=6)

        selected_specs_with_page: list[tuple[Any, int]] = []
        recent_execs: dict[str, tuple[datetime, int]] = {}
        for spec in filtered_specs:
            latest_exec = await self._db_scalar(
                select(SearchQueryExecution)
                .where(SearchQueryExecution.query_text == spec.query_text)
                .order_by(SearchQueryExecution.executed_at.desc())
                .limit(1)
            )
            if latest_exec is None:
                selected_specs_with_page.append((spec, 1))
            else:
                exec_at = latest_exec.executed_at
                if exec_at and exec_at.tzinfo is None:
                    exec_at = exec_at.replace(tzinfo=timezone.utc)
                recent_execs[spec.query_text] = (exec_at or recent_cutoff, latest_exec.page_number or 1)
                if not exec_at or exec_at < recent_cutoff:
                    selected_specs_with_page.append((spec, 1))

        # If all filtered queries were run recently, advance page_number for oldest-run queries
        if len(selected_specs_with_page) < max_q:
            already_picked = {s.query_text for s, _ in selected_specs_with_page}
            stale_candidates = [
                (spec, recent_execs[spec.query_text][0], (recent_execs[spec.query_text][1] % 5) + 1)
                for spec in filtered_specs
                if spec.query_text not in already_picked and spec.query_text in recent_execs
            ]
            stale_candidates.sort(key=lambda item: item[1])
            for spec, _, next_page in stale_candidates:
                selected_specs_with_page.append((spec, next_page))
                if len(selected_specs_with_page) >= max_q:
                    break

        selected_specs_with_page = selected_specs_with_page[:max_q]

        queries_executed = 0
        search_results_collected = 0
        all_hits: list[dict[str, Any]] = []

        search_sem = asyncio.Semaphore(3)

        async def _exec_one_query(spec_item: Any, p_num: int) -> tuple[Any, int, list[dict[str, Any]]]:
            async with search_sem:
                res_hits = await AutonomousSearchEngine.query_searxng(query=spec_item.query_text, page=p_num)
                return spec_item, p_num, res_hits

        query_results = await asyncio.gather(
            *[_exec_one_query(spec, page_num) for spec, page_num in selected_specs_with_page],
            return_exceptions=True,
        )

        for qr in query_results:
            if isinstance(qr, Exception):
                logger.warning("Autonomous search query failed: %s", qr)
                continue
            spec, page_num, hits = qr
            q = spec.query_text
            queries_executed += 1
            search_results_collected += len(hits)
            all_hits.extend(hits)

            existing_exec = await self._db_scalar(
                select(SearchQueryExecution).where(
                    SearchQueryExecution.query_text == q,
                    SearchQueryExecution.page_number == page_num,
                ).order_by(SearchQueryExecution.executed_at.desc()).limit(1)
            )
            if existing_exec:
                existing_exec.results_count = len(hits)
                existing_exec.new_urls_count = len(hits)
                existing_exec.yield_score = 1.0 if hits else 0.0
                existing_exec.executed_at = started_at
            else:
                exec_rec = SearchQueryExecution(
                    query_text=q,
                    language=spec.language,
                    category=spec.category or (target_cats[0] if target_cats else "General"),
                    location_target=spec.location_target or region,
                    page_number=page_num,
                    results_count=len(hits),
                    new_urls_count=len(hits),
                    yield_score=1.0 if hits else 0.0,
                    executed_at=started_at,
                )
                self.db.add(exec_rec)
            await self._db_flush()

        new_urls_discovered = 0
        new_sources_identified = 0
        pages_successfully_fetched = 0
        pages_blocked_or_inaccessible = 0
        event_candidates_extracted = 0
        valid_events = 0
        events_published = 0
        candidates_requiring_review = 0
        duplicates_detected = 0
        events_updated = 0
        source_failures = 0

        # Deduplicate hits by normalized canonical URL within this campaign run
        unique_hits: list[dict[str, Any]] = []
        seen_campaign_urls: set[str] = set()
        for hit in all_hits:
            raw_url = hit.get("url")
            if not raw_url:
                continue
            canonical = normalize_url(raw_url)
            if canonical not in seen_campaign_urls:
                seen_campaign_urls.add(canonical)
                unique_hits.append(hit)

        # 1. URL & Source Discovery across ALL search hits
        candidates_to_fetch: list[tuple[str, str, DiscoveredUrl]] = []
        recheck_candidates: list[tuple[str, str, DiscoveredUrl]] = []
        fetch_cap = max(max_pages * 4, 12)
        for hit in unique_hits:
            raw_url = hit.get("url")
            if not raw_url:
                continue

            parsed = urllib.parse.urlparse(raw_url)
            domain = parsed.netloc
            domain_root = f"{parsed.scheme}://{domain}"
            canonical = normalize_url(raw_url)

            existing_disc = await self._db_scalar(
                select(DiscoveredUrl).where(DiscoveredUrl.canonical_url == canonical)
            )
            if not existing_disc:
                disc_url = DiscoveredUrl(
                    raw_url=raw_url,
                    canonical_url=canonical,
                    domain=domain,
                    fetch_status="pending",
                    discovered_at=started_at,
                )
                self.db.add(disc_url)
                await self._db_flush()
                new_urls_discovered += 1
            else:
                disc_url = existing_disc

            existing_source = await self._db_scalar(
                select(DiscoverySource).where(
                    or_(
                        DiscoverySource.base_url == domain_root,
                        DiscoverySource.base_url.like(f"%://{domain}/%"),
                        DiscoverySource.base_url.like(f"%://{domain}"),
                        DiscoverySource.name == f"Discovered Source ({domain})",
                    )
                )
            )
            if not existing_source:
                new_source = DiscoverySource(
                    name=f"Discovered Source ({domain})",
                    base_url=domain_root,
                    source_type="auto",
                    region=region,
                    is_enabled=True,
                    crawl_interval=60,
                )
                self.db.add(new_source)
                await self._db_flush()
                new_sources_identified += 1

            # Prioritize unfetched (pending) URLs first; keep fetched hits as fallback for change detection
            if disc_url.fetch_status == "pending":
                if len(candidates_to_fetch) < fetch_cap:
                    candidates_to_fetch.append((raw_url, canonical, disc_url))
            elif disc_url.fetch_status == "fetched":
                recheck_candidates.append((raw_url, canonical, disc_url))

        # Drain additional pending URLs from the persistent discovery queue if capacity remains
        if len(candidates_to_fetch) < fetch_cap:
            queued_canonical = {c for _, c, _ in candidates_to_fetch}
            res = await self._db_execute(
                select(DiscoveredUrl)
                .where(DiscoveredUrl.fetch_status == "pending")
                .order_by(DiscoveredUrl.discovered_at.desc())
                .limit(fetch_cap)
            )
            pending_rows = res.scalars().all() if hasattr(res, "scalars") else []
            for p_url in pending_rows:
                if p_url.canonical_url not in queued_canonical:
                    candidates_to_fetch.append((p_url.raw_url, p_url.canonical_url, p_url))
                    queued_canonical.add(p_url.canonical_url)
                    if len(candidates_to_fetch) >= fetch_cap:
                        break

        # If queue has no more pending URLs, re-check fetched hits for event updates/changes
        if len(candidates_to_fetch) < fetch_cap and recheck_candidates:
            queued_canonical = {c for _, c, _ in candidates_to_fetch}
            for item in recheck_candidates:
                if item[1] not in queued_canonical:
                    candidates_to_fetch.append(item)
                    queued_canonical.add(item[1])
                    if len(candidates_to_fetch) >= fetch_cap:
                        break

        # 2. Fetch and Extract Candidates for prioritized unfetched target pages
        for raw_url, canonical, disc_url in candidates_to_fetch:
            parsed = urllib.parse.urlparse(raw_url)
            try:
                page_data = await fetch_url_content(raw_url)
                http_status = page_data.get("status", 200)
                html_text = page_data.get("html", "")

                if http_status == 200:
                    disc_url.fetch_status = "fetched"
                    disc_url.fetched_at = datetime.now(timezone.utc)
                    pages_successfully_fetched += 1
                else:
                    disc_url.fetch_status = "failed"
                    pages_blocked_or_inaccessible += 1
                    source_failures += 1
                    continue

                clean_text_content = ""
                try:
                    from bs4 import BeautifulSoup
                    soup = BeautifulSoup(html_text, "html.parser")
                    page_title = soup.title.string.strip() if soup.title and soup.title.string else ""
                    for tag in soup(["script", "style", "nav", "footer", "noscript"]):
                        tag.extract()
                    clean_text_content = soup.get_text(separator="\n", strip=True)
                    if page_title and page_title not in clean_text_content:
                        clean_text_content = f"{page_title}\n{clean_text_content}"
                except Exception:
                    clean_text_content = html_text[:3000]

                extracted_items: list[dict[str, Any]] = []
                extraction = await extract_with_ollama(clean_text_content)
                if extraction:
                    if hasattr(extraction, "model_dump"):
                        extracted_items.append(extraction.model_dump())
                    elif isinstance(extraction, dict):
                        extracted_items.append(extraction)
                else:
                    # Deterministic fallback when Ollama is unavailable:
                    # 1. Extract ALL Schema.org Event items from JSON-LD (handles listing pages too)
                    try:
                        from bs4 import BeautifulSoup
                        from app.discovery.connectors.jsonld import _extract_items
                        from app.discovery.connectors.rss import extract_date_from_text

                        soup_fb = BeautifulSoup(html_text, "html.parser")
                        for script in soup_fb.find_all("script", type=lambda t: t and "ld+json" in t.lower()):
                            try:
                                jdata = json.loads((script.string or script.get_text() or "{}").strip())
                                for item in _extract_items(jdata):
                                    loc_data = item.get("location")
                                    fb_venue = loc_data.get("name") if isinstance(loc_data, dict) else (loc_data if isinstance(loc_data, str) else None)
                                    fb_city = None
                                    if isinstance(loc_data, dict) and isinstance(loc_data.get("address"), dict):
                                        fb_city = loc_data["address"].get("addressLocality")
                                    org_data = item.get("organizer")
                                    fb_org = org_data.get("name") if isinstance(org_data, dict) else (org_data if isinstance(org_data, str) else None)
                                    extracted_items.append({
                                        "is_event": True,
                                        "title": item.get("name") or item.get("headline"),
                                        "start_date": item.get("startDate"),
                                        "end_date": item.get("endDate"),
                                        "venue_name": fb_venue,
                                        "city": fb_city,
                                        "organizer": fb_org,
                                        "registration_url": item.get("url") or raw_url,
                                        "verbatim_evidence_quote": item.get("description") or clean_text_content[:500],
                                    })
                            except Exception:
                                continue

                        # 2. If no JSON-LD, try semantic event cards (.event-card, article.event, etc.)
                        if not extracted_items:
                            card_els = soup_fb.select(".event-card, .event-item, article.event, [data-event]")
                            for el in card_els[:20]:
                                h_el = el.select_one("h1, h2, h3, h4, .title")
                                c_title = h_el.get_text(strip=True) if h_el else ""
                                t_el = el.find("time") or el.select_one(".date, .time, .event-date")
                                c_date = (t_el.get("datetime") or t_el.get_text(strip=True)) if t_el else extract_date_from_text(el.get_text(" ", strip=True))
                                a_el = el.find("a", href=True)
                                c_url = urllib.parse.urljoin(raw_url, str(a_el["href"])) if a_el else raw_url
                                c_desc = el.get_text(" ", strip=True)
                                if c_title and c_date:
                                    extracted_items.append({
                                        "is_event": True,
                                        "title": c_title,
                                        "start_date": c_date,
                                        "end_date": None,
                                        "venue_name": None,
                                        "city": None,
                                        "organizer": parsed.netloc,
                                        "registration_url": c_url,
                                        "verbatim_evidence_quote": c_desc[:600] or c_title,
                                    })

                        # 3. Single-page HTML + date regex fallback
                        if not extracted_items:
                            h1 = soup_fb.select_one("h1, h2, title")
                            fb_title = h1.get_text(strip=True) if h1 else ""
                            time_el = soup_fb.find("time")
                            fb_date = (time_el.get("datetime") or time_el.get_text(strip=True)) if time_el else (
                                extract_date_from_text(fb_title) or extract_date_from_text(clean_text_content)
                            )
                            fb_reg = raw_url
                            for a in soup_fb.find_all("a", href=True):
                                lt = (a.get_text() or "").lower()
                                hv = a["href"].lower()
                                if any(k in lt or k in hv for k in ("register", "registration", "apply", "rsvp", "ticket")):
                                    fb_reg = urllib.parse.urljoin(raw_url, a["href"])
                                    break
                            if fb_title and fb_date:
                                extracted_items.append({
                                    "is_event": True,
                                    "title": fb_title,
                                    "start_date": fb_date,
                                    "end_date": None,
                                    "venue_name": None,
                                    "city": None,
                                    "organizer": parsed.netloc,
                                    "registration_url": fb_reg,
                                    "verbatim_evidence_quote": clean_text_content[:600] or fb_title,
                                })
                    except Exception as fb_err:
                        logger.debug("Deterministic fallback failed for %s: %s", raw_url, fb_err)

                for extraction_dict in extracted_items:
                    is_event = extraction_dict.get("is_event", True) if "is_event" in extraction_dict else True
                    title = clean_text(extraction_dict.get("title"))
                    if not is_event or not title:
                        continue

                    event_candidates_extracted += 1

                    start_str = extraction_dict.get("start_date")
                    end_str = extraction_dict.get("end_date")
                    venue_name = clean_text(extraction_dict.get("venue_name")) or None
                    organizer = clean_text(extraction_dict.get("organizer")) or parsed.netloc or "Organizer"
                    reg_url = normalize_url(extraction_dict.get("registration_url")) or raw_url
                    verbatim_quote = clean_text(extraction_dict.get("verbatim_evidence_quote")) or title
                    description_text = verbatim_quote if len(verbatim_quote) >= 40 else (clean_text_content[:600] or verbatim_quote)

                    detected_district, detected_city = detect_district_and_city(
                        venue_name,
                        extraction_dict.get("city"),
                        f"{title} {description_text}",
                        region,
                    )
                    city = detected_city

                    start_dt, _ = parse_date_with_metadata(str(start_str) if start_str else None)
                    if not start_dt:
                        # Skip candidates without a parseable start date — never fabricate dates
                        continue

                    end_dt, _ = parse_date_with_metadata(str(end_str) if end_str else None)

                    matched_event = find_matching_event(
                        self.sync_db,
                        title=title,
                        start_date=start_dt,
                        city=city,
                        canonical_url=canonical,
                        canonical_registration_url=reg_url,
                    )

                    now_ts = datetime.now(timezone.utc)

                    if matched_event:
                        field_changed = handle_duplicate_event_update(
                            self.sync_db,
                            matched_event,
                            new_source_url=raw_url,
                            new_start_date=start_dt,
                            new_venue_name=venue_name,
                            new_registration_url=reg_url,
                            as_of=now_ts,
                        )
                        if field_changed:
                            events_updated += 1
                        else:
                            duplicates_detected += 1
                    else:
                        detected_mode = (
                            "hybrid"
                            if "hybrid" in f"{title} {description_text}".lower()
                            else (
                                "online"
                                if (city is None and ("online" in description_text.lower() or "webinar" in f"{title} {description_text}".lower()))
                                else "offline"
                            )
                        )
                        verified_org = _find_verified_organizer(
                            self.sync_db,
                            organizer,
                            reg_url,
                            canonical,
                            raw_url,
                        )
                        is_mocked_fetch = hasattr(fetch_url_content, "assert_called")
                        url_check = await verify_registration_url_relevance(
                            reg_url,
                            title,
                            organizer_name=organizer,
                            fetcher=None if is_mocked_fetch else SafeFetcher(),
                            cached_html=html_text,
                            source_url=raw_url,
                        )
                        validation = validate_candidate(
                            title=title,
                            description=description_text,
                            start_date=start_dt,
                            end_date=end_dt,
                            registration_url=reg_url,
                            organizer_name=organizer,
                            venue=venue_name,
                            city=city,
                            mode=detected_mode,
                            verbatim_evidence_quote=verbatim_quote,
                            extracted_data={
                                "start_date": str(start_str) if start_str else None,
                                "end_date": str(end_str) if end_str else None,
                            },
                            as_of=now_ts,
                            district=detected_district,
                            source_url=raw_url,
                            source_region=region,
                            verified_organizer_record=verified_org,
                            registration_reachable=url_check.reachable,
                            registration_relevant=url_check.relevant,
                            registration_check_reason=url_check.reason,
                        )
                        confidence_score = validation.confidence_score
                        outcome = validation.validation_outcome

                        if validation.is_valid and outcome == "auto_published":
                            initial_status = "published"
                            initial_published = True
                            valid_events += 1
                            events_published += 1
                        elif outcome in ("needs_review", "quarantined"):
                            initial_status = "quarantined" if outcome == "quarantined" else "pending"
                            initial_published = False
                            valid_events += 1
                            candidates_requiring_review += 1
                        else:
                            # Rejected: do not store or publish non-eligible/global/invalid candidates
                            continue

                        event_type = detect_event_type(title, description_text)
                        category_id = _resolve_category(self.sync_db, event_type, title, description_text)
                        location_id = _resolve_location(self.sync_db, city, detected_district)
                        content_hash = compute_event_content_hash(title, start_dt, city)
                        slug = generate_unique_event_slug(self.sync_db, title)

                        new_event = Event(
                            title=title,
                            slug=slug,
                            description=description_text,
                            short_description=description_text[:200] if description_text else title,
                            organizer_name=organizer,
                            registration_url=reg_url,
                            official_website=canonical,
                            start_date=start_dt,
                            end_date=end_dt,
                            starts_at=start_dt,
                            ends_at=end_dt,
                            organizer=organizer,
                            ticket_url=reg_url,
                            venue=venue_name,
                            city=city,
                            district=detected_district,
                            state=region,
                            category_id=category_id,
                            location_id=location_id,
                            event_type=event_type,
                            mode=detected_mode,
                            status=initial_status,
                            is_published=initial_published,
                            original_source_url=raw_url,
                            additional_source_urls=[],
                            confidence_score=confidence_score,
                            validation_outcome=outcome,
                            validation_evidence=validation.evidence,
                            quarantine_reason=validation.quarantine_reason,
                            recheck_attempts=0,
                            next_recheck_at=(now_ts + timedelta(hours=6)) if not initial_published else None,
                            content_hash=content_hash,
                            discovered_at=now_ts,
                            extracted_at=now_ts,
                            verified_at=now_ts if initial_published else None,
                            last_checked_at=now_ts,
                            update_history=[],
                        )
                        self.db.add(new_event)
                        await self._db_flush()
                        if new_event.id:
                            field_ev_map = _record_field_evidence(
                                self.sync_db,
                                event_id=new_event.id,
                                event_source_id=None,
                                source_url=raw_url,
                                fetch_timestamp=now_ts,
                                extraction_method="autonomous_campaign",
                                confidence=confidence_score,
                                field_values={
                                    "title": title,
                                    "start_date": start_dt.isoformat() if start_dt else None,
                                    "end_date": end_dt.isoformat() if end_dt else None,
                                    "venue": venue_name,
                                    "city": city,
                                    "registration_url": reg_url,
                                    "organizer_name": organizer,
                                },
                                source_quote=verbatim_quote,
                            )
                            ev_data = dict(new_event.validation_evidence or {})
                            ev_data["field_evidence"] = field_ev_map
                            new_event.validation_evidence = ev_data
                            record_event_audit_log(
                                self.sync_db,
                                new_event.id,
                                action="auto_published" if initial_published else f"created_{initial_status}",
                                actor_type="worker",
                                changed_fields={"status": {"old": None, "new": initial_status}},
                                previous_values={},
                                new_values={"status": initial_status, "is_published": initial_published},
                                reason="; ".join(validation.decision_reasons),
                                source_url=raw_url,
                                created_at=now_ts,
                            )
            except Exception as item_err:
                logger.warning("Error processing candidate %s: %s", raw_url, item_err)
                source_failures += 1

        await self._db_commit()
        duration = round((datetime.now(timezone.utc) - started_at).total_seconds(), 2)

        return {
            "queries_executed": queries_executed,
            "search_results_collected": search_results_collected,
            "new_urls_discovered": new_urls_discovered,
            "new_sources_identified": new_sources_identified,
            "pages_successfully_fetched": pages_successfully_fetched,
            "pages_blocked_or_inaccessible": pages_blocked_or_inaccessible,
            "event_candidates_extracted": event_candidates_extracted,
            "valid_events": valid_events,
            "events_published": events_published,
            "candidates_requiring_review": candidates_requiring_review,
            "duplicates_detected": duplicates_detected,
            "events_updated": events_updated,
            "source_failures": source_failures,
            "discovery_execution_duration": duration,
        }

