import json
import logging
import re
from typing import Any
from urllib.parse import urljoin
import feedparser

from app.discovery.connectors.base import BaseConnector, RawCandidate
from app.models import DiscoverySource

logger = logging.getLogger(__name__)

EVENT_DATE_PATTERNS = [
    # "13th & 14th November 2026" or "13th - 14th November 2026" or "13 to 14 November 2026"
    re.compile(r"(\d{1,2}(?:st|nd|rd|th)?\s*(?:&|-|to)\s*\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4})", re.IGNORECASE),
    # "13th November 2026" or "13 November 2026"
    re.compile(r"(\b\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}\b)", re.IGNORECASE),
    # "November 13, 2026"
    re.compile(r"(\b[A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}\b)", re.IGNORECASE),
    # "2026-11-13"
    re.compile(r"(\b\d{4}-\d{2}-\d{2}\b)"),
    # "13/11/2026" or "13-11-2026"
    re.compile(r"(\b\d{1,2}[/-]\d{1,2}[/-]\d{4}\b)"),
]


def extract_date_from_text(text: str) -> str | None:
    """Extracts an event date string mentioned in title or summary text."""
    if not text:
        return None
    for pattern in EVENT_DATE_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1).strip()
    return None


class RSSConnector(BaseConnector):
    """Extracts event candidates from RSS and Atom XML feeds without inventing dates."""

    async def extract_candidates(
        self,
        source: DiscoverySource,
        fetcher: Any,
    ) -> list[RawCandidate]:
        response = await fetcher.fetch(source.base_url)
        content = response.text

        feed = feedparser.parse(content)
        if feed.bozo and not feed.entries:
            logger.warning("Feedparser error parsing %s: %s", source.base_url, feed.bozo_exception)
            return []

        source_config = source.request_config or {}
        enrich_item_pages = source_config.get("enrich_item_pages", True)
        max_enrichments = int(source_config.get("max_item_enrichments", 25))
        enrichments_done = 0

        candidates: list[RawCandidate] = []
        for entry in feed.entries:
            title = (entry.get("title") or "").strip()
            raw_link = (entry.get("link") or "").strip()
            if not title or not raw_link:
                continue
            link = urljoin(source.base_url, raw_link)

            summary = entry.get("summary") or entry.get("description") or ""
            if isinstance(summary, dict):
                summary = summary.get("value", "")

            # Look for explicit event dates in tags/extensions used by common
            # RSS event plugins and feeds.
            start_date_str = (
                entry.get("ev_startdate")
                or entry.get("start_date")
                or entry.get("event_start")
                or entry.get("startDate")
                or entry.get("dtstart")
                or entry.get("date")
            )
            end_date_str = (
                entry.get("ev_enddate")
                or entry.get("end_date")
                or entry.get("event_end")
                or entry.get("endDate")
                or entry.get("dtend")
            )

            venue = None
            city = None
            district = None
            banner_url = None
            reg_url = link
            mode = None
            fee = None

            author_detail = entry.get("author_detail") or {}
            organizer = entry.get("author") or (author_detail.get("name") if isinstance(author_detail, dict) else None)

            # Enrich from item page JSON-LD when explicit RSS event date is missing
            if not start_date_str and enrich_item_pages and enrichments_done < max_enrichments:
                try:
                    enrichments_done += 1
                    item_resp = await fetcher.fetch(link)
                    item_html = getattr(item_resp, "text", "") or ""
                    if "<script" in item_html.lower() and "ld+json" in item_html.lower():
                        from bs4 import BeautifulSoup
                        from app.discovery.connectors.jsonld import _extract_items

                        item_soup = BeautifulSoup(item_html, "html.parser")
                        for script in item_soup.find_all("script", type=lambda t: t and "ld+json" in t.lower()):
                            try:
                                jdata = json.loads((script.string or script.get_text() or "{}").strip())
                                ev_items = _extract_items(jdata)
                                if not ev_items:
                                    continue
                                ev = ev_items[0]
                                start_date_str = ev.get("startDate") or start_date_str
                                end_date_str = ev.get("endDate") or end_date_str
                                if ev.get("description") and len(str(ev["description"])) > len(summary):
                                    summary = str(ev["description"])
                                org_data = ev.get("organizer")
                                if isinstance(org_data, dict) and org_data.get("name"):
                                    organizer = org_data.get("name")
                                elif isinstance(org_data, str) and org_data.strip():
                                    organizer = org_data.strip()
                                loc_data = ev.get("location")
                                if isinstance(loc_data, dict):
                                    venue = loc_data.get("name") or venue
                                    addr = loc_data.get("address")
                                    if isinstance(addr, dict):
                                        city = addr.get("addressLocality") or city
                                        district = addr.get("addressRegion") or district
                                    elif isinstance(addr, str):
                                        city = addr or city
                                img_data = ev.get("image")
                                if isinstance(img_data, str):
                                    banner_url = img_data
                                elif isinstance(img_data, list) and img_data and isinstance(img_data[0], str):
                                    banner_url = img_data[0]
                                elif isinstance(img_data, dict):
                                    banner_url = img_data.get("url")
                                offers = ev.get("offers")
                                if isinstance(offers, dict):
                                    reg_url = offers.get("url") or reg_url
                                    try:
                                        fee = float(offers["price"]) if offers.get("price") is not None else fee
                                    except (ValueError, TypeError):
                                        pass
                                break
                            except Exception:
                                continue
                except Exception as exc:
                    logger.debug("Item page enrichment skipped for %s: %s", link, exc)

            # If still no explicit event date, attempt extraction from title or summary text
            if not start_date_str:
                extracted = extract_date_from_text(title) or extract_date_from_text(summary)
                if extracted:
                    start_date_str = extracted

            # Some event feeds expose only Atom's published timestamp. Keep this
            # opt-out because it is the only usable date for those feeds, while
            # allowing article/news feeds to disable the fallback explicitly.
            if not start_date_str and source_config.get("use_published_as_event_date", True):
                start_date_str = entry.get("published") or entry.get("updated")

            tags = [t.get("term", "") for t in entry.get("tags", []) if isinstance(t, dict) and t.get("term")]

            # External ID
            ext_id = str(entry.get("id") or link)

            # Ensure raw_payload is JSON-serializable (feedparser includes time.struct_time)
            try:
                safe_payload = json.loads(json.dumps(dict(entry), default=str))
            except Exception:
                safe_payload = {"title": title, "link": link}

            candidates.append(
                RawCandidate(
                    title=title,
                    url=link,
                    description=summary,
                    short_description=summary[:200] if summary else None,
                    start_date_str=str(start_date_str) if start_date_str else None,
                    end_date_str=str(end_date_str) if end_date_str else None,
                    organizer=organizer,
                    registration_url=reg_url,
                    banner_url=banner_url,
                    mode=mode,
                    venue=venue,
                    city=city,
                    district=district,
                    participation_fee=fee,
                    tags=tags,
                    external_id=ext_id,
                    raw_payload=safe_payload,
                )
            )

        return candidates
