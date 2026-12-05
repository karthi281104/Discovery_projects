import logging
from typing import Any
from urllib.parse import urljoin

from app.discovery.connectors.base import BaseConnector, RawCandidate
from app.models import DiscoverySource

logger = logging.getLogger(__name__)


def _resolve_dotted(obj: Any, path: str) -> Any:
    """Resolves a dotted field path like 'regnRequirements.start_regn_dt' safely."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


class APIConnector(BaseConnector):
    """JSON REST API connector for documented event feeds and platform APIs."""

    async def extract_candidates(
        self,
        source: DiscoverySource,
        fetcher: Any,
    ) -> list[RawCandidate]:
        cfg = source.request_config or {}
        custom_headers = cfg.get("headers", {})

        response = await fetcher.fetch(source.base_url, headers=custom_headers)
        data = response.json()

        items_key = cfg.get("items_key")
        if items_key and isinstance(data, dict):
            resolved = _resolve_dotted(data, items_key)
            items = resolved if isinstance(resolved, list) else []
        elif isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            # Auto-detect common container keys (including nested e.g. data.data)
            for key in ("events", "items", "data", "results", "records"):
                if key in data:
                    val = data[key]
                    if isinstance(val, list):
                        items = val
                        break
                    if isinstance(val, dict) and isinstance(val.get("data"), list):
                        items = val["data"]
                        break
            else:
                items = [data]
        else:
            items = []

        field_map = cfg.get("field_mapping", {})
        url_prefix = cfg.get("url_prefix") or source.base_url
        default_event_type = cfg.get("default_event_type")
        candidates: list[RawCandidate] = []

        for item in items:
            if not isinstance(item, dict):
                continue

            def get_f(field_name: str, *fallback_names: str) -> Any:
                if field_name in field_map:
                    mapped = field_map[field_name]
                    val = _resolve_dotted(item, mapped) if "." in mapped else item.get(mapped)
                    if val is not None:
                        return val
                for name in (field_name, *fallback_names):
                    val = _resolve_dotted(item, name) if "." in name else item.get(name)
                    if val is not None:
                        return val
                return None

            title = get_f("title", "name", "event_name", "headline")
            if not title:
                continue

            url = get_f("url", "public_url", "link", "event_url", "website")
            full_url = urljoin(url_prefix, str(url).lstrip("/")) if (url and cfg.get("url_prefix")) else (urljoin(source.base_url, str(url)) if url else source.base_url)

            start_date_str = get_f("start_date", "starts_at", "startDate", "regnRequirements.start_regn_dt", "date", "start")
            end_date_str = get_f("end_date", "ends_at", "endDate", "regnRequirements.end_regn_dt", "end")
            description = get_f("description", "summary", "details", "desc", "seo_details.description")
            if not description:
                description = f"{title} — event opportunity discovered from {source.name}."
            organizer = get_f("organizer", "organizer_name", "organisation.name", "host", "by")
            banner_url = get_f("banner_url", "banner_mobile.image_url", "image", "image_url", "logoUrl2", "logo", "thumbnail")
            venue = get_f("venue", "location_name", "address")
            city = get_f("city", "town")
            district = get_f("district")
            raw_mode = get_f("mode", "event_mode", "region")
            mode = str(raw_mode).lower() if str(raw_mode or "").lower() in ("online", "offline", "hybrid") else "offline"
            event_type = get_f("event_type", "type", "category") or default_event_type
            reg_url = get_f("registration_url", "ticket_url", "register_url") or full_url
            ext_id = get_f("id", "event_id", "slug")

            fee = None
            fee_raw = get_f("fee", "price", "participation_fee")
            if fee_raw is not None:
                try:
                    fee = float(fee_raw)
                except (ValueError, TypeError):
                    fee = None

            candidates.append(
                RawCandidate(
                    title=str(title).strip(),
                    url=full_url,
                    description=str(description).strip() if description else None,
                    short_description=str(description)[:200] if description else None,
                    start_date_str=str(start_date_str) if start_date_str else None,
                    end_date_str=str(end_date_str) if end_date_str else None,
                    organizer=str(organizer).strip() if organizer else None,
                    registration_url=str(reg_url) if reg_url else full_url,
                    banner_url=str(banner_url) if banner_url else None,
                    event_type=str(event_type).lower() if event_type else None,
                    mode=mode,
                    venue=str(venue) if venue else None,
                    city=str(city) if city else None,
                    district=str(district) if district else None,
                    participation_fee=fee,
                    external_id=str(ext_id) if ext_id else full_url,
                    raw_payload=item,
                )
            )

        return candidates

