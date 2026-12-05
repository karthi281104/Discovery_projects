"""Autonomous search agent discovering events via SearXNG with smart combinator and queue management."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import itertools
import logging
import os
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse
import uuid

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.discovery.fetcher import SafeFetcher
from app.discovery.locking import acquire_lease, make_lock_owner_id, release_lease
from app.discovery.normalizer import normalize_url
from app.models import (
    DiscoveredUrl,
    DiscoverySource,
    SearchCampaign,
    SearchQueryExecution,
    SearchResult,
)

logger = logging.getLogger(__name__)

# ==========================================
# Combinator Constants
# ==========================================

LOCATIONS = [
    "Chennai",
    "Coimbatore",
    "Madurai",
    "Tiruchirappalli",
    "Salem",
    "Tirunelveli",
    "Vellore",
    "Tamil Nadu",
]

CATEGORIES_EN = [
    "Hackathon",
    "Symposium",
    "Workshop",
    "Conference",
    "Cultural Fest",
    "Tech Meetup",
    "Exhibition",
    "Book Fair",
]

CATEGORIES_TA = [
    "கருத்தரங்கம்",
    "திருவிழா",
    "போட்டி",
    "நிகழ்ச்சி",
]

ORGANIZER_KEYWORDS = [
    "College",
    "University",
    "TNSI",
    "StartupTN",
    "Community",
]

# Dynamic time markers — always use the current and next year
def _get_time_markers() -> list[str]:
    current_year = datetime.now(timezone.utc).year
    return ["upcoming", str(current_year), str(current_year + 1), "registration"]

TIME_MARKERS = _get_time_markers()

NON_EVENT_EXTENSIONS = {
    ".pdf", ".zip", ".tar", ".gz", ".png", ".jpg", ".jpeg", ".gif",
    ".svg", ".webp", ".mp4", ".mp3", ".avi", ".docx", ".doc", ".xlsx",
    ".xls", ".csv", ".exe", ".dmg", ".pkg", ".apk", ".ico"
}

AUTH_WALL_PATTERNS = [
    r"/login\b", r"/signin\b", r"/sign-in\b", r"/signup\b", r"/sign-up\b",
    r"/auth\b", r"/account\b", r"/user/register\b", r"/wp-login\.php",
    r"/wp-admin", r"/cart\b", r"/checkout\b", r"/password\b",
    r"/privacy-policy\b", r"/terms-of-service\b"
]

# Domains to skip — generic aggregators, social media, and non-event domains
BLOCKED_SEARCH_DOMAINS = {
    "facebook.com", "instagram.com", "twitter.com", "x.com",
    "youtube.com", "linkedin.com", "quora.com", "reddit.com",
    "wikipedia.org", "wikimedia.org", "amazon.in", "amazon.com",
    "flipkart.com", "snapdeal.com", "olx.com", "justdial.com",
    "practo.com", "naukri.com", "indeed.com", "glassdoor.com",
}


@dataclass(frozen=True)
class QuerySpecification:
    query_text: str
    language: str
    category: Optional[str] = None
    location_target: Optional[str] = None


@dataclass(frozen=True)
class SearchHit:
    url: str
    title: str
    snippet: str
    score: float = 0.0


def is_valid_event_url(url: str | None) -> bool:
    """Filters out non-event binaries, assets, and auth walls."""
    if not url:
        return False
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False

    domain = parsed.netloc.lower()

    path_lower = parsed.path.lower()

    # Filter out non-event files
    for ext in NON_EVENT_EXTENSIONS:
        if path_lower.endswith(ext):
            return False

    # Filter out auth walls & non-event endpoints
    for pattern in AUTH_WALL_PATTERNS:
        if re.search(pattern, path_lower):
            return False

    return True


def generate_autonomous_queries(max_queries: int = 50) -> list[QuerySpecification]:
    """
    Autonomous Query Combinator:
    Combines locations, categories, languages, organizer keywords, and time markers.
    Uses clean unquoted queries targeting current & upcoming year for high search recall.
    """
    specs: list[QuerySpecification] = []
    now_utc = datetime.now(timezone.utc)
    current_year = now_utc.year
    next_year = current_year + 1
    # In late Nov/Dec, prioritize next_year alongside current_year
    primary_years = [str(next_year), str(current_year)] if now_utc.month >= 11 else [str(current_year), str(next_year)]

    # 1. English: Region + Category + Year (clean unquoted queries for high recall)
    for yr in primary_years:
        for cat in CATEGORIES_EN:
            query_str = f"{cat} Tamil Nadu {yr} registration"
            specs.append(QuerySpecification(query_str, language="en", category=cat, location_target="Tamil Nadu"))

    # 2. Tamil: Specific event types & Tamil category terms (placed early so both en & ta appear in small caps)
    for yr in primary_years:
        for ta_term in CATEGORIES_TA:
            query_str = f"தமிழ்நாடு {ta_term} {yr}"
            specs.append(QuerySpecification(query_str, language="ta", category=ta_term, location_target="Tamil Nadu"))

    for loc, ta_term in itertools.product(LOCATIONS[:4], CATEGORIES_TA):
        query_str = f"{ta_term} {loc} {primary_years[0]} நிகழ்வுகள்"
        specs.append(QuerySpecification(query_str, language="ta", category=ta_term, location_target=loc))

    # 3. English: City + Category + Year
    for yr in primary_years:
        for loc, cat in itertools.product(LOCATIONS[:5], CATEGORIES_EN[:5]):
            query_str = f"{cat} {loc} {yr}"
            specs.append(QuerySpecification(query_str, language="en", category=cat, location_target=loc))

    # 4. English: Organizer + Category + Location
    for org, cat, loc in itertools.product(ORGANIZER_KEYWORDS[:4], CATEGORIES_EN[:4], LOCATIONS[:4]):
        query_str = f"{org} {cat} {loc} {primary_years[0]}"
        specs.append(QuerySpecification(query_str, language="en", category=cat, location_target=loc))

    # 5. Remaining Location + Category combinations
    for loc, cat in itertools.product(LOCATIONS, CATEGORIES_EN):
        query_str = f"upcoming {cat} {loc} {primary_years[0]}"
        specs.append(QuerySpecification(query_str, language="en", category=cat, location_target=loc))

    # Deduplicate while preserving order
    seen = set()
    unique_specs: list[QuerySpecification] = []
    for spec in specs:
        if spec.query_text not in seen:
            seen.add(spec.query_text)
            unique_specs.append(spec)
        if len(unique_specs) >= max_queries:
            break

    return unique_specs


def build_queries(
    *,
    region: str = "Tamil Nadu",
    categories: tuple[str, ...] = ("hackathon", "conference", "workshop", "symposium", "meetup"),
    languages: tuple[str, ...] = ("en", "ta"),
) -> list[str]:
    """Compatibility helper returning query strings."""
    specs = generate_autonomous_queries(max_queries=60)
    filtered = [
        s.query_text for s in specs
        if s.language in languages and (not region or s.location_target in (region, "Tamil Nadu") or region in s.query_text)
    ]
    if not filtered:
        filtered = [s.query_text for s in specs if s.language in languages]
    return list(dict.fromkeys(filtered))


_SEARXNG_UNAVAILABLE_UNTIL: dict[str, float] = {}
_CIRCUIT_COOLDOWN_SECONDS = 60.0


def _candidate_searxng_endpoints(base_url: str) -> list[str]:
    clean = base_url.rstrip("/")
    endpoints = [f"{clean}/search"]
    in_docker = os.path.exists("/.dockerenv")
    if "searxng:8080" in clean and not in_docker:
        endpoints.append("http://localhost:8080/search")
    elif "localhost:8080" in clean and in_docker:
        endpoints.append("http://searxng:8080/search")
    return endpoints


async def _search_duckduckgo_fallback(query: str, max_results: int = 10, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Open-source zero-key fallback search via `ddgs` (with HTML fallback) when SearXNG is unreachable."""
    def _run_ddgs() -> list[dict[str, Any]]:
        from ddgs import DDGS
        raw = DDGS(timeout=int(min(timeout, 8))).text(query, max_results=max_results, backend="auto")
        out: list[dict[str, Any]] = []
        for r in raw or []:
            href = (r.get("href") or r.get("url") or "").strip()
            if not href:
                continue
            out.append({
                "url": href,
                "title": r.get("title", ""),
                "content": r.get("body", "") or r.get("snippet", ""),
                "score": 0.6,
            })
        return out

    try:
        results = await asyncio.wait_for(asyncio.to_thread(_run_ddgs), timeout=min(timeout, 10.0))
        if results:
            logger.info("DDGS fallback query='%s' returned %d results", query, len(results))
            return results
    except Exception as exc:
        logger.debug("DDGS fallback failed for '%s': %s", query, exc)

    try:
        from bs4 import BeautifulSoup
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=3.0), follow_redirects=True) as client:
            resp = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                    "Referer": "https://html.duckduckgo.com/",
                },
            )
            if resp.status_code != 200:
                return []
            soup = BeautifulSoup(resp.text, "html.parser")
            results: list[dict[str, Any]] = []
            for res in soup.select(".result")[:max_results]:
                a_tag = res.select_one("a.result__a")
                snippet_tag = res.select_one(".result__snippet")
                if not a_tag or not a_tag.get("href"):
                    continue
                href = str(a_tag["href"]).strip()
                if "uddg=" in href:
                    from urllib.parse import parse_qs, unquote
                    qs = parse_qs(urlparse(href).query)
                    if "uddg" in qs and qs["uddg"]:
                        href = unquote(qs["uddg"][0])
                results.append({
                    "url": href,
                    "title": a_tag.get_text(strip=True),
                    "content": snippet_tag.get_text(strip=True) if snippet_tag else "",
                    "score": 0.5,
                })
            logger.info("DuckDuckGo HTML fallback query='%s' returned %d results", query, len(results))
            return results
    except Exception as exc:
        logger.debug("DuckDuckGo HTML fallback failed for '%s': %s", query, exc)
        return []


async def search_searxng(
    base_url: str,
    query: str,
    *,
    page: int = 1,
    results: int = 10,
    timeout: float = 15.0,
) -> list[SearchHit]:
    """
    SearXNG API Client:
    Makes async request to SearXNG search API (with localhost/container & DDG fallback),
    canonicalizes URLs, and drops non-event targets.
    """
    endpoints = _candidate_searxng_endpoints(base_url)

    params = {
        "q": query,
        "format": "json",
        "pageno": page,
        "categories": "general",
    }
    payload: dict[str, Any] | None = None
    now_mono = time.monotonic()

    for endpoint in endpoints:
        if now_mono < _SEARXNG_UNAVAILABLE_UNTIL.get(endpoint, 0.0):
            continue
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=2.0), follow_redirects=True) as client:
                response = await client.get(
                    endpoint,
                    params=params,
                    headers={"User-Agent": settings.discovery_user_agent},
                )
                response.raise_for_status()
                payload = response.json()
                _SEARXNG_UNAVAILABLE_UNTIL.pop(endpoint, None)
                break
        except Exception as exc:
            _SEARXNG_UNAVAILABLE_UNTIL[endpoint] = time.monotonic() + _CIRCUIT_COOLDOWN_SECONDS
            logger.warning("SearXNG search error for '%s' (endpoint %s): %s", query, endpoint, exc)
            continue

    raw_items = (payload or {}).get("results", [])
    if payload is None:
        raw_items = await _search_duckduckgo_fallback(query, max_results=results, timeout=timeout)

    hits: list[SearchHit] = []
    for item in raw_items[:results]:
        raw_url = item.get("url")
        if not is_valid_event_url(raw_url):
            continue

        canonical = normalize_url(raw_url)
        if not is_valid_event_url(canonical):
            continue

        title = str(item.get("title", ""))
        snippet = str(item.get("content", ""))
        score = float(item.get("score", 0.0) or 0.0)

        hits.append(SearchHit(url=canonical, title=title, snippet=snippet, score=score))

    return hits


def _source_name(url: str) -> str:
    host = urlparse(url).hostname or url
    return f"Autodiscovered: {host}"[:160]


def _classify_hit(hit: SearchHit, region: str) -> float:
    text = f"{hit.title} {hit.snippet}".lower()
    keywords = (
        "event", "register", "registration", "conference", "workshop",
        "hackathon", "symposium", "meetup", "fest", "exhibition"
    )
    score = hit.score
    if any(keyword in text for keyword in keywords):
        score += 0.25
    if region.lower() in text:
        score += 0.20
    return min(score, 1.0)


async def verify_searxng_available(base_url: str, *, timeout: float = 5.0) -> bool:
    """Check whether any candidate SearXNG endpoint responds with HTTP 200 JSON/HTML."""
    endpoints = _candidate_searxng_endpoints(base_url)
    for endpoint in endpoints:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=2.0), follow_redirects=True) as client:
                resp = await client.get(
                    endpoint,
                    params={"q": "tamil nadu", "format": "json"},
                    headers={"User-Agent": settings.discovery_user_agent},
                )
                if resp.status_code == 200:
                    return True
        except Exception:
            continue
    return False


async def execute_autonomous_search(
    db: Session,
    *,
    base_url: Optional[str] = None,
    max_queries: int = 20,
    results_per_query: int = 10,
    languages: Optional[list[str] | tuple[str, ...]] = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """
    Executes autonomous query combinator, queries SearXNG, logs search_query_executions,
    and inserts new candidate canonical URLs into discovered_urls queue.
    """
    target_url = base_url or settings.effective_search_url or "http://searxng:8080"
    specs = generate_autonomous_queries(max_queries=max(max_queries * 4, 60))
    if languages:
        lang_set = {lang.strip().lower() for lang in languages if lang and lang.strip()}
        if lang_set:
            filtered_specs = [s for s in specs if s.language.lower() in lang_set]
            if filtered_specs:
                specs = filtered_specs
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    total_queries_run = 0
    total_results_found = 0
    total_new_urls = 0

    for spec in specs:
        if total_queries_run >= max_queries:
            break
        now = datetime.now(timezone.utc)
        # Find the next page not yet run today (up to page 3)
        page_num = 1
        while page_num <= 3:
            existing_run = db.scalar(
                select(SearchQueryExecution.id).where(
                    SearchQueryExecution.query_text == spec.query_text,
                    SearchQueryExecution.page_number == page_num,
                    SearchQueryExecution.executed_at >= today_start,
                    SearchQueryExecution.executed_at < today_end,
                )
            )
            if not existing_run:
                break
            page_num += 1
        if page_num > 3:
            logger.debug("Search query exhausted today (pages 1-3), skipping: %s", spec.query_text)
            continue

        hits = await search_searxng(
            target_url,
            spec.query_text,
            page=page_num,
            results=results_per_query,
            timeout=timeout,
        )
        total_queries_run += 1
        total_results_found += len(hits)
        new_urls_in_query = 0

        for hit in hits:
            domain = urlparse(hit.url).netloc.lower()
            existing_url = db.scalar(
                select(DiscoveredUrl.id).where(DiscoveredUrl.canonical_url == hit.url)
            )
            if not existing_url:
                # Classify URL
                classification = "listing_hub" if any(k in hit.url for k in ("/events", "/calendar", "/feed")) else "event_page"
                discovered = DiscoveredUrl(
                    id=uuid.uuid4(),
                    raw_url=hit.url,
                    canonical_url=hit.url,
                    domain=domain,
                    classification=classification,
                    fetch_status="pending",
                    http_status=None,
                    discovered_at=now,
                )
                db.add(discovered)
                new_urls_in_query += 1
                total_new_urls += 1

        # Log query execution (committed once after the loop to avoid partial persistence)
        yield_score = (new_urls_in_query / len(hits)) if hits else 0.0
        log_entry = SearchQueryExecution(
            id=uuid.uuid4(),
            query_text=spec.query_text,
            language=spec.language,
            category=spec.category,
            location_target=spec.location_target,
            page_number=page_num,
            results_count=len(hits),
            new_urls_count=new_urls_in_query,
            yield_score=yield_score,
            executed_at=now,
        )
        db.add(log_entry)

    db.commit()

    return {
        "queries_executed": total_queries_run,
        "results_collected": total_results_found,
        "new_urls_queued": total_new_urls,
    }


async def run_search_campaign(
    db: Session,
    *,
    fetcher: SafeFetcher | None = None,
    region: str = "Tamil Nadu",
    require_searxng: bool = False,
) -> SearchCampaign:
    """
    Autonomous search campaign integrating queue insertion, logging,
    distributed lease locking, and source discovery.
    """
    target_url = settings.effective_search_url or (
        settings.discovery_search_url or settings.searxng_url or settings.searxng_base_url or ""
    ).strip()
    if settings.discovery_search_enabled and not target_url:
        raise ValueError(
            "Autonomous search is enabled (DISCOVERY_SEARCH_ENABLED=true) but no SearXNG URL "
            "(DISCOVERY_SEARCH_URL / SEARXNG_URL) is configured."
        )
    if not target_url:
        target_url = "http://searxng:8080"

    if require_searxng:
        ok = await verify_searxng_available(target_url, timeout=min(5.0, float(settings.discovery_request_timeout or 5.0)))
        if not ok:
            raise RuntimeError(
                f"Configured SearXNG search endpoint '{target_url}' is unavailable."
            )

    lock_key = "scheduler:search_campaign"
    lease_seconds = max(300, int(settings.discovery_request_timeout or 15) * 40)
    owner_id = make_lock_owner_id()
    now = datetime.now(timezone.utc)

    # Mark crashed/abandoned running search campaigns older than the lease window as failed
    cutoff = now - timedelta(seconds=lease_seconds)
    abandoned_campaigns = db.scalars(
        select(SearchCampaign).where(
            SearchCampaign.status == "running",
            SearchCampaign.started_at < cutoff,
        )
    ).all()
    for abandoned in abandoned_campaigns:
        abandoned.status = "failed"
        abandoned.completed_at = now
        abandoned.error_message = "Search campaign lease expired after worker crash or timeout"
    if abandoned_campaigns:
        db.commit()

    # Acquire distributed lock so multiple replicas never run concurrent search campaigns
    held_owner = acquire_lease(db, lock_key, owner_id=owner_id, lease_seconds=lease_seconds, as_of=now)
    if held_owner is None:
        existing_running = db.scalar(
            select(SearchCampaign)
            .where(SearchCampaign.status == "running")
            .order_by(SearchCampaign.started_at.desc())
            .limit(1)
        )
        if existing_running is not None:
            return existing_running
        raise RuntimeError("Search campaign is currently locked by another worker replica")

    started_at = datetime.now(timezone.utc)
    campaign = SearchCampaign(started_at=started_at, status="running", region=region)
    db.add(campaign)
    db.commit()
    db.refresh(campaign)

    if fetcher is None:
        fetcher = SafeFetcher()

    discovered_sources: dict[str, DiscoverySource] = {}

    try:
        # 1. Run autonomous search and queue URLs
        langs = [l.strip() for l in (settings.discovery_search_languages or "en,ta").split(",") if l.strip()] or ["en", "ta"]
        stats = await execute_autonomous_search(
            db,
            base_url=target_url,
            max_queries=settings.discovery_search_max_queries or 12,
            results_per_query=settings.discovery_search_results_per_query or 10,
            languages=langs,
            timeout=settings.discovery_request_timeout or 15.0,
        )
        campaign.queries_executed = stats["queries_executed"]
        campaign.results_collected = stats["results_collected"]

        # 2. Pick top discovered URLs for immediate source conversion
        pending_urls = db.scalars(
            select(DiscoveredUrl)
            .where(DiscoveredUrl.fetch_status == "pending")
            .order_by(DiscoveredUrl.discovered_at.desc())
            .limit(10)
        ).all()

        for d_url in pending_urls:
            canonical = d_url.canonical_url
            source = db.scalar(select(DiscoverySource).where(DiscoverySource.base_url == canonical))
            if source is None:
                source = DiscoverySource(
                    name=_source_name(canonical),
                    base_url=canonical,
                    source_type="auto",
                    region=region,
                    crawl_interval=settings.discovery_search_interval_minutes or 360,
                    request_config={"autodiscovered": True},
                )
                db.add(source)
                db.flush()
                campaign.sources_discovered += 1
            discovered_sources[canonical] = source
            # Mark as fetched only after run_discovery_for_source actually fetches it below
            d_url.fetch_status = "pending"
            d_url.fetched_at = None
            db.commit()

        # Ingest from newly discovered sources and update DiscoveredUrl fetch_status
        from app.discovery.service import run_discovery_for_source
        url_map = {d.canonical_url: d for d in pending_urls}
        for canonical, source in discovered_sources.items():
            d_url = url_map.get(canonical)
            try:
                run = await run_discovery_for_source(db, source.id, fetcher)
                if d_url:
                    d_url.fetch_status = "fetched" if run.status in ("success", "partial") else "failed"
                    d_url.fetched_at = datetime.now(timezone.utc)
                    db.commit()
            except Exception as e:
                logger.debug("Source discovery run skipped for %s: %s", source.base_url, e)
                if d_url:
                    d_url.fetch_status = "failed"
                    d_url.fetched_at = datetime.now(timezone.utc)
                    db.commit()

        campaign.status = "success"

    except Exception as exc:
        campaign.status = "failed"
        campaign.error_message = str(exc)
        logger.exception("Autonomous search campaign #%s failed", campaign.id)
    finally:
        completed_at = datetime.now(timezone.utc)
        campaign.completed_at = completed_at
        campaign.duration_ms = int((completed_at - started_at).total_seconds() * 1000)
        db.commit()
        release_lease(db, lock_key, owner_id)
        db.refresh(campaign)

    return campaign


IGNORED_SEARCH_EXTENSIONS = (
    ".pdf", ".docx", ".xlsx", ".zip", ".jpg", ".png", ".svg"
)


class AutonomousSearchEngine:
    """Autonomous search engine interface providing SearXNG querying, filtering, and canonicalization."""

    def __init__(self, base_url: Optional[str] = None):
        configured = (
            base_url
            or settings.effective_search_url
            or "http://localhost:8080"
        )
        self.base_url = configured.rstrip("/")

    async def execute_raw_search(self, query_text: str, page: int = 1) -> list[dict[str, Any]]:
        params = {
            "q": query_text,
            "format": "json",
            "categories": "general",
            "pageno": page,
        }
        endpoints_to_try = _candidate_searxng_endpoints(self.base_url)
        now_mono = time.monotonic()

        for endpoint in endpoints_to_try:
            if now_mono < _SEARXNG_UNAVAILABLE_UNTIL.get(endpoint, 0.0):
                continue
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=2.0), follow_redirects=True) as client:
                    response = await client.get(
                        endpoint,
                        params=params,
                        headers={"User-Agent": getattr(settings, "discovery_user_agent", "TamilEventDiscoveryBot/1.0")},
                    )
                    if response.status_code != 200:
                        logger.error("SearXNG error %s from %s: %s", response.status_code, endpoint, response.text)
                        continue

                    data = response.json()
                    raw_results = data.get("results", [])
                    _SEARXNG_UNAVAILABLE_UNTIL.pop(endpoint, None)
                    logger.info("SearXNG query='%s' returned %d results", query_text, len(raw_results))
                    return raw_results
            except Exception as e:
                _SEARXNG_UNAVAILABLE_UNTIL[endpoint] = time.monotonic() + _CIRCUIT_COOLDOWN_SECONDS
                logger.debug("SearXNG endpoint %s failed for query '%s': %s", endpoint, query_text, e)
                continue

        logger.debug("SearXNG unavailable for query '%s'; using DDGS fallback", query_text)
        return await _search_duckduckgo_fallback(query_text)

    def filter_and_canonicalize(
        self,
        raw_results: list[dict[str, Any]],
        existing_urls: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        clean_candidates = []
        existing = existing_urls or set()
        seen_urls: set[str] = set(existing)

        for item in raw_results:
            raw_url = (item.get("url") or "").strip()
            if not raw_url or not is_valid_event_url(raw_url):
                continue

            url = normalize_url(raw_url)
            if not url or url in seen_urls or not is_valid_event_url(url):
                continue

            parsed = urlparse(url)
            domain = parsed.netloc.lower()

            if any(domain == b or domain.endswith(f".{b}") for b in BLOCKED_SEARCH_DOMAINS):
                continue

            if parsed.path.lower().endswith(IGNORED_SEARCH_EXTENSIONS):
                continue

            seen_urls.add(url)
            clean_candidates.append({
                "url": url,
                "domain": domain,
                "title": item.get("title", ""),
                "content": item.get("content", ""),
                "snippet": item.get("content", ""),
                "score": float(item.get("score", 0.0) or 0.0),
            })

        return clean_candidates

    @classmethod
    async def query_searxng(
        cls_or_self,
        query_text: str = "",
        page: int = 1,
        base_url: Optional[str] = None,
        query: str = "",
        **kwargs,
    ) -> list[dict[str, Any]]:
        target_query = query_text or query or kwargs.get("q", "")
        if isinstance(cls_or_self, AutonomousSearchEngine):
            engine = cls_or_self
            if base_url:
                engine.base_url = base_url.rstrip("/")
        else:
            engine = cls_or_self(base_url=base_url)

        raw_results = await engine.execute_raw_search(target_query, page=page)
        return engine.filter_and_canonicalize(raw_results)

