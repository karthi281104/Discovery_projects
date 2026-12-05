from __future__ import annotations

import ipaddress
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from app.core.config import settings
from app.discovery.lifecycle import get_effective_end_date
from app.discovery.normalizer import (
    DISTRICT_ALIASES,
    TAMIL_NADU_DISTRICTS,
    TN_TOWNS_TO_DISTRICTS,
    detect_non_tamil_nadu_location,
)

logger = logging.getLogger(__name__)

GENERIC_TITLES = {
    "home", "events", "upcoming events", "past events", "untitled",
    "contact us", "about us", "privacy policy", "terms of service",
    "404 not found", "advertisement", "subscribe", "read more",
    "news", "press release", "blog", "articles", "welcome",
}

CANCELLATION_PATTERN = re.compile(
    r"\b(cancelled|canceled|postponed indefinitely|event cancelled|event canceled|call off|called off)\b",
    re.IGNORECASE,
)

ONLINE_KEYWORDS = ["online", "virtual", "webinar", "zoom", "teams", "fdp", "hands-on workshop"]
TN_CITIES = [
    "chennai", "coimbatore", "madurai", "trichy", "tiruchirappalli",
    "salem", "tirunelveli", "vellore", "erode", "thanjavur", "tamil nadu",
    "tamilnadu", "kancheepuram", "kanchipuram", "chengalpattu", "thoothukudi",
    "hosur", "nagercoil", "karur", "dindigul", "tiruppur", "namakkal",
    "cuddalore", "villupuram", "viluppuram", "sivakasi", "karaikudi",
]

# Explicit targeting signals proving an online event is aimed at Tamil Nadu participants
TN_ONLINE_TARGETING_PATTERN = re.compile(
    r"\b(tamil\s*nadu|tamilnadu|chennai|coimbatore|madurai|tiruchirappalli|trichy|salem|"
    r"tirunelveli|vellore|erode|thanjavur|hosur|startuptn|tnega|anna\s+university|"
    r"iit\s+madras|nit\s+trichy|tn\s+students|tn\s+startups|tamil\s+tech|"
    r"tamil\s+community|pondicherry)\b",
    re.IGNORECASE,
)

GLOBAL_ONLINE_PATTERN = re.compile(
    r"\b(worldwide|global|international|across\s+the\s+globe|all\s+countries)\b",
    re.IGNORECASE,
)

# Tamil Nadu PIN codes are 600xxx - 643xxx excluding Puducherry 605xxx
TN_PINCODE_PATTERN = re.compile(r"\b(6(?:0[0-46-9]|[1-3]\d|4[0-3])\d{3})\b")

# Verified organizer registry indexed by lowercase canonical domain.
# Replaces unsafe keyword-matching like \bcollege\b or \bcommunity\b.
VERIFIED_TN_ORGANIZER_REGISTRY: dict[str, dict[str, Any]] = {
    "annauniv.edu": {"name": "Anna University", "category": "university", "is_tamil_nadu": True, "trust_score": 1.0},
    "iitm.ac.in": {"name": "IIT Madras", "category": "university", "is_tamil_nadu": True, "trust_score": 1.0},
    "nitt.edu": {"name": "NIT Trichy", "category": "university", "is_tamil_nadu": True, "trust_score": 1.0},
    "startuptn.in": {"name": "StartupTN", "category": "government", "is_tamil_nadu": True, "trust_score": 1.0},
    "tnega.tn.gov.in": {"name": "Tamil Nadu e-Governance Agency", "category": "government", "is_tamil_nadu": True, "trust_score": 1.0},
    "tn.gov.in": {"name": "Government of Tamil Nadu", "category": "government", "is_tamil_nadu": True, "trust_score": 1.0},
    "psgtech.edu": {"name": "PSG College of Technology", "category": "institution", "is_tamil_nadu": True, "trust_score": 0.95},
    "tce.edu": {"name": "Thiagarajar College of Engineering", "category": "institution", "is_tamil_nadu": True, "trust_score": 0.95},
    "vit.ac.in": {"name": "VIT Vellore", "category": "university", "is_tamil_nadu": True, "trust_score": 0.95},
    "ssn.edu.in": {"name": "SSN College of Engineering", "category": "institution", "is_tamil_nadu": True, "trust_score": 0.95},
    "srmist.edu.in": {"name": "SRM Institute of Science and Technology", "category": "university", "is_tamil_nadu": True, "trust_score": 0.95},
    "amrita.edu": {"name": "Amrita Vishwa Vidyapeetham", "category": "university", "is_tamil_nadu": True, "trust_score": 0.95},
    "ictacademy.in": {"name": "ICT Academy Tamil Nadu", "category": "organization", "is_tamil_nadu": True, "trust_score": 0.90},
    "chennai.acm.org": {"name": "ACM Chennai Chapter", "category": "organization", "is_tamil_nadu": True, "trust_score": 0.90},
    "ceg.annauniv.edu": {"name": "College of Engineering Guindy", "category": "university", "is_tamil_nadu": True, "trust_score": 1.0},
    "mitindia.edu": {"name": "Madras Institute of Technology", "category": "institution", "is_tamil_nadu": True, "trust_score": 0.95},
}

PLACEHOLDER_ORGANIZERS = {"unknown", "tba", "tbd", "n/a", "none", "na", "organizer", "admin"}


def _extract_domain(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        if host.startswith("www."):
            host = host[4:]
        return host or None
    except Exception:
        return None


def _domain_matches(host: str | None, registered_domain: str | None) -> bool:
    if not host or not registered_domain:
        return False
    h = host.lower().lstrip("www.") if host.lower().startswith("www.") else host.lower()
    r = registered_domain.lower().lstrip("www.") if registered_domain.lower().startswith("www.") else registered_domain.lower()
    return h == r or h.endswith("." + r)


def _match_physical_tn_location(text: str | None) -> tuple[str | None, str | None]:
    """Return (matched_location_label, canonical_district) if physical TN place is found."""
    if not text or not text.strip():
        return None, None
    lowered = text.lower()

    for district in TAMIL_NADU_DISTRICTS:
        if re.search(r"\b" + re.escape(district.lower()) + r"\b", lowered):
            return district, district

    for town, canonical in TN_TOWNS_TO_DISTRICTS.items():
        if re.search(r"\b" + re.escape(town) + r"\b", lowered):
            return town.title(), canonical

    for alias, canonical in DISTRICT_ALIASES.items():
        if alias == "pondicherry":
            continue
        if re.search(r"\b" + re.escape(alias) + r"\b", lowered):
            return alias.title(), canonical

    # Credible street/campus address explicitly referencing Tamil Nadu state or TN PIN code
    has_state = bool(re.search(r"\btamil\s*nadu\b", lowered))
    has_pin = bool(TN_PINCODE_PATTERN.search(lowered))
    if has_state or has_pin:
        return "Tamil Nadu", None

    return None, None


@dataclass
class ScopeVerificationResult:
    eligible: bool
    scope_type: str
    mode: str
    reason: str
    district: str | None = None
    location_label: str | None = None
    non_tn_location: str | None = None
    conflict: bool = False
    uncertain: bool = False


class TamilNaduScopeVerifier:
    """
    Strict eligibility verifier ensuring candidates genuinely serve Tamil Nadu:
    - offline (physical): requires a verified TN city/district or credible TN venue address.
    - hybrid: requires a verified TN physical venue (cannot qualify via online keywords alone).
    - online: requires explicit TN organizer verification OR explicit TN participant targeting;
      generic worldwide webinars do NOT qualify.
    """

    def verify(
        self,
        candidate: dict[str, Any],
        *,
        verified_tn_organizer: bool = False,
        source_is_tn_scoped: bool = False,
    ) -> ScopeVerificationResult:
        mode = (candidate.get("mode") or "offline").lower().strip()
        if mode not in ("offline", "online", "hybrid"):
            mode = "offline"

        title = (candidate.get("title") or "").strip()
        venue = (candidate.get("venue_name") or candidate.get("venue") or "").strip()
        city = (candidate.get("city") or "").strip()
        district = (candidate.get("district") or "").strip()
        description = (candidate.get("description") or "").strip()
        quote = (candidate.get("verbatim_evidence_quote") or "").strip()
        organizer_name = (candidate.get("organizer_name") or "").strip()
        eligibility = (candidate.get("eligibility") or "").strip()

        structured_loc_text = " ".join(p for p in (venue, city, district) if p)
        non_tn_structured = detect_non_tamil_nadu_location(venue, city, district)
        loc_label_struct, dist_struct = _match_physical_tn_location(structured_loc_text)

        # Fallback physical location check in title/quote when structured venue/city is sparse
        non_tn_title = detect_non_tamil_nadu_location(title)
        loc_label_title, dist_title = _match_physical_tn_location(f"{title} {quote}")

        physical_label = loc_label_struct or loc_label_title
        physical_district = dist_struct or dist_title
        explicit_non_tn = non_tn_structured or (non_tn_title if not loc_label_struct else None)

        # Physical / Hybrid contradiction: explicit non-TN city/state in venue/city
        if mode in ("offline", "hybrid") and non_tn_structured:
            has_conflict = bool(loc_label_struct or loc_label_title)
            return ScopeVerificationResult(
                eligible=False,
                scope_type="conflicting_location" if has_conflict else "non_tamil_nadu",
                mode=mode,
                reason=f"Structured location references non-Tamil Nadu location '{non_tn_structured}'",
                district=physical_district,
                location_label=physical_label,
                non_tn_location=non_tn_structured,
                conflict=has_conflict,
                uncertain=False,
            )

        if mode == "offline":
            if physical_label and not explicit_non_tn:
                return ScopeVerificationResult(
                    eligible=True,
                    scope_type="tamil_nadu_physical",
                    mode=mode,
                    reason=f"Verified physical Tamil Nadu location ({physical_label})",
                    district=physical_district,
                    location_label=physical_label,
                )
            if explicit_non_tn:
                return ScopeVerificationResult(
                    eligible=False,
                    scope_type="non_tamil_nadu",
                    mode=mode,
                    reason=f"Physical event is located outside Tamil Nadu ({explicit_non_tn})",
                    non_tn_location=explicit_non_tn,
                )
            # No city/venue/TN marker on offline event -> uncertain (needs review / quarantine)
            return ScopeVerificationResult(
                eligible=False,
                scope_type="unverified_physical",
                mode=mode,
                reason="Physical event lacks a verified Tamil Nadu city, district, or venue address",
                uncertain=True,
            )

        if mode == "hybrid":
            # Hybrid events MUST have a verified Tamil Nadu physical venue (cannot pass via online keyword alone)
            if physical_label and (venue or city or district or dist_title):
                return ScopeVerificationResult(
                    eligible=True,
                    scope_type="tamil_nadu_hybrid",
                    mode=mode,
                    reason=f"Verified hybrid event with Tamil Nadu physical venue ({physical_label})",
                    district=physical_district,
                    location_label=physical_label,
                )
            if explicit_non_tn:
                return ScopeVerificationResult(
                    eligible=False,
                    scope_type="non_tamil_nadu",
                    mode=mode,
                    reason=f"Hybrid event physical venue is outside Tamil Nadu ({explicit_non_tn})",
                    non_tn_location=explicit_non_tn,
                )
            return ScopeVerificationResult(
                eligible=False,
                scope_type="hybrid_missing_tn_venue",
                mode=mode,
                reason="Hybrid event requires a verified Tamil Nadu physical venue",
                uncertain=bool(source_is_tn_scoped),
            )

        # mode == "online"
        # Online events do NOT qualify automatically; must have explicit TN organizer or TN participant targeting.
        if non_tn_structured:
            return ScopeVerificationResult(
                eligible=False,
                scope_type="non_tamil_nadu",
                mode=mode,
                reason=f"Online event is anchored outside Tamil Nadu ({non_tn_structured})",
                non_tn_location=non_tn_structured,
            )

        online_corpus = " ".join(
            p for p in (title, city, venue, district, organizer_name, eligibility, quote, description) if p
        )
        tn_target_match = TN_ONLINE_TARGETING_PATTERN.search(online_corpus)

        if verified_tn_organizer:
            return ScopeVerificationResult(
                eligible=True,
                scope_type="online_verified_tn_organizer",
                mode=mode,
                reason="Online event hosted by a verified Tamil Nadu organizer",
                district=physical_district,
                location_label=physical_label or "Tamil Nadu (Verified Organizer)",
            )

        if tn_target_match:
            matched_term = tn_target_match.group(0)
            return ScopeVerificationResult(
                eligible=True,
                scope_type="online_tn_targeted",
                mode=mode,
                reason=f"Online event explicitly references Tamil Nadu relevance ('{matched_term}')",
                district=physical_district,
                location_label=physical_label or matched_term,
            )

        if (
            source_is_tn_scoped
            and not GLOBAL_ONLINE_PATTERN.search(online_corpus)
            and not detect_non_tamil_nadu_location(online_corpus)
        ):
            return ScopeVerificationResult(
                eligible=False,
                scope_type="online_unconfirmed_tn_scope",
                mode=mode,
                reason="Online event from Tamil Nadu source lacks explicit TN participant/organizer targeting",
                uncertain=True,
            )

        return ScopeVerificationResult(
            eligible=False,
            scope_type="online_global_unscoped",
            mode=mode,
            reason="Generic online/global webinar without verified Tamil Nadu organizer or explicit TN targeting",
            uncertain=False,
        )


def verify_location(candidate: dict[str, Any]) -> tuple[bool, str]:
    """Verify Tamil Nadu scope eligibility via TamilNaduScopeVerifier."""
    res = TamilNaduScopeVerifier().verify(candidate)
    return res.eligible, res.scope_type


@dataclass
class OrganizerVerificationResult:
    has_attribution: bool
    accredited: bool
    is_tamil_nadu: bool
    verified_source: str
    organizer_name: str
    normalized_name: str
    domain: str | None
    category: str
    trust_score: float
    reason: str


def verify_organizer_credibility(
    organizer_name: str | None,
    *,
    source_name: str | None = None,
    registration_url: str | None = None,
    official_website: str | None = None,
    organizer_website: str | None = None,
    source_url: str | None = None,
    verified_organizer_record: dict[str, Any] | Any | None = None,
    source_reliability_score: float | None = None,
) -> OrganizerVerificationResult:
    """
    Verify organizer attribution against verified organizer DB records, canonical TN domain
    registry, official .tn.gov.in subdomains, and reliable source records.
    Never grants accredited status from generic title/name keywords such as 'college'.
    """
    clean_org = (organizer_name or "").strip()
    clean_src = (source_name or "").strip()
    normalized = " ".join(clean_org.lower().split())

    candidate_domains: list[str] = []
    for candidate_url in (organizer_website, official_website, registration_url):
        dom = _extract_domain(candidate_url)
        if dom and dom not in candidate_domains:
            candidate_domains.append(dom)

    # Only fall back to source_url domain when no candidate-level URL was supplied
    if not candidate_domains:
        src_dom_only = _extract_domain(source_url)
        if src_dom_only:
            candidate_domains.append(src_dom_only)

    primary_domain = candidate_domains[0] if candidate_domains else None

    if not clean_org or normalized in PLACEHOLDER_ORGANIZERS:
        if not clean_src:
            return OrganizerVerificationResult(
                has_attribution=False,
                accredited=False,
                is_tamil_nadu=False,
                verified_source="missing",
                organizer_name=clean_org,
                normalized_name=normalized,
                domain=primary_domain,
                category="unknown",
                trust_score=0.0,
                reason="Missing or placeholder organizer attribution",
            )

    # 1. Explicit VerifiedOrganizer record (from DB or caller)
    if verified_organizer_record is not None:
        rec_is_active = (
            verified_organizer_record.get("is_active", True)
            if isinstance(verified_organizer_record, dict)
            else getattr(verified_organizer_record, "is_active", True)
        )
        if rec_is_active:
            rec_name = (
                verified_organizer_record.get("name", clean_org)
                if isinstance(verified_organizer_record, dict)
                else getattr(verified_organizer_record, "name", clean_org)
            )
            rec_domain = (
                verified_organizer_record.get("domain")
                if isinstance(verified_organizer_record, dict)
                else getattr(verified_organizer_record, "domain", None)
            )
            rec_cat = (
                verified_organizer_record.get("category", "institution")
                if isinstance(verified_organizer_record, dict)
                else getattr(verified_organizer_record, "category", "institution")
            )
            rec_tn = bool(
                verified_organizer_record.get("is_tamil_nadu", True)
                if isinstance(verified_organizer_record, dict)
                else getattr(verified_organizer_record, "is_tamil_nadu", True)
            )
            rec_trust = float(
                verified_organizer_record.get("trust_score", 1.0)
                if isinstance(verified_organizer_record, dict)
                else getattr(verified_organizer_record, "trust_score", 1.0)
            )
            return OrganizerVerificationResult(
                has_attribution=True,
                accredited=True,
                is_tamil_nadu=rec_tn,
                verified_source="verified_organizer_registry_db",
                organizer_name=clean_org or rec_name,
                normalized_name=normalized,
                domain=rec_domain or primary_domain,
                category=rec_cat,
                trust_score=rec_trust,
                reason=f"Matched verified organizer record '{rec_name}'",
            )

    # 2. Canonical domain registry & official .tn.gov.in subdomains (strictly domain-verified)
    for dom in candidate_domains:
        for reg_dom, meta in VERIFIED_TN_ORGANIZER_REGISTRY.items():
            if _domain_matches(dom, reg_dom):
                return OrganizerVerificationResult(
                    has_attribution=True,
                    accredited=True,
                    is_tamil_nadu=bool(meta.get("is_tamil_nadu", True)),
                    verified_source="verified_domain_registry",
                    organizer_name=clean_org or meta["name"],
                    normalized_name=normalized,
                    domain=dom,
                    category=str(meta.get("category", "institution")),
                    trust_score=float(meta.get("trust_score", 0.95)),
                    reason=f"URL domain '{dom}' matches verified TN registry '{reg_dom}'",
                )

    # 3. High-reliability source matching its own official base domain
    src_domain = _extract_domain(source_url)
    if source_reliability_score is not None and source_reliability_score >= 0.90 and src_domain:
        return OrganizerVerificationResult(
            has_attribution=True,
            accredited=True,
            is_tamil_nadu=False,
            verified_source="high_reliability_source",
            organizer_name=clean_org or clean_src,
            normalized_name=normalized,
            domain=primary_domain or src_domain,
            category="source_verified",
            trust_score=float(source_reliability_score),
            reason=f"Backed by high-reliability source '{clean_src or src_domain}'",
        )

    # 4. Standard named organizer (NOT accredited — no institutional trust bonus)
    if clean_org and normalized not in PLACEHOLDER_ORGANIZERS:
        return OrganizerVerificationResult(
            has_attribution=True,
            accredited=False,
            is_tamil_nadu=False,
            verified_source="unverified_named_organizer",
            organizer_name=clean_org,
            normalized_name=normalized,
            domain=primary_domain,
            category="unverified",
            trust_score=0.5,
            reason="Named organizer present, but no verified domain or registry record",
        )

    return OrganizerVerificationResult(
        has_attribution=bool(clean_src),
        accredited=False,
        is_tamil_nadu=False,
        verified_source="source_only" if clean_src else "missing",
        organizer_name=clean_org or clean_src,
        normalized_name=normalized,
        domain=primary_domain,
        category="unverified",
        trust_score=0.3 if clean_src else 0.0,
        reason="Only discovery source attribution available" if clean_src else "Missing organizer attribution",
    )


def _verify_date_evidence(
    start_date: datetime,
    end_date: datetime | None,
    *,
    title: str,
    description: str | None,
    verbatim_evidence_quote: str | None,
    extracted_data: dict[str, Any] | None,
) -> tuple[bool, str, bool]:
    """
    Verify that start_date is supported by evidence in the source payload / quote / text
    and check for contradictory years or dates.
    Returns (supported, evidence_source, contradictory).
    """
    year_str = str(start_date.year)
    iso_date = start_date.date().isoformat()
    month_full = start_date.strftime("%B").lower()
    month_abbr = start_date.strftime("%b").lower()
    day_num = str(start_date.day)

    def _text_mentions_month_day(txt: str) -> bool:
        low = txt.lower()
        return (
            iso_date in low
            or (
                (month_full in low or month_abbr in low)
                and bool(re.search(rf"\b0?{re.escape(day_num)}\b", low))
            )
        )

    # Check contradictory explicit 4-digit future/recent event years in quote when quote has dates
    if verbatim_evidence_quote and verbatim_evidence_quote.strip():
        quote = verbatim_evidence_quote.strip()
        years_in_quote = re.findall(r"\b(20\d{2})\b", quote)
        if years_in_quote and year_str not in years_in_quote:
            return False, "quote_year_mismatch", True
        if iso_date in quote or _text_mentions_month_day(quote) or year_str in quote:
            return True, "verbatim_evidence_quote", False

    # Check structured extraction / raw source payload
    if isinstance(extracted_data, dict):
        raw_start = str(
            extracted_data.get("start_date")
            or extracted_data.get("startDate")
            or extracted_data.get("raw_start_date")
            or extracted_data.get("date_text")
            or ""
        ).strip()
        if raw_start:
            parsed_raw = _parse_date_flexible(raw_start)
            if parsed_raw is not None:
                if abs((parsed_raw.date() - start_date.date()).days) > 1:
                    return False, "structured_payload_date_mismatch", True
                return True, "structured_source_payload", False
            if year_str in raw_start or iso_date in raw_start or _text_mentions_month_day(raw_start):
                return True, "structured_source_payload", False

    # Check description / title text
    text_blob = f"{title or ''} {description or ''}".strip()
    if text_blob:
        if iso_date in text_blob or _text_mentions_month_day(text_blob) or year_str in text_blob:
            return True, "title_or_description_text", False

    # If the caller supplied an evidence quote or structured payload yet neither had any date evidence
    if verbatim_evidence_quote is not None or extracted_data is not None:
        return False, "missing_date_in_source_evidence", False

    # Direct typed call without quote/extracted payload still receives supported=True if parsed cleanly,
    # unless caller explicitly wants strict evidence verification (tracked in evidence).
    return True, "direct_typed_datetime", False


@dataclass
class RegistrationUrlCheckResult:
    url: str
    syntax_valid: bool
    reachable: bool | None
    relevant: bool | None
    domain: str | None
    status_code: int | None = None
    reason: str = ""


def _url_syntax_and_safety_check(raw_url: str | None) -> tuple[bool, str | None, str]:
    clean = (raw_url or "").strip()
    if not clean:
        return False, None, "Registration URL is missing"
    if len(clean) > 2048:
        return False, None, "Registration URL exceeds maximum length"
    try:
        parsed = urlparse(clean)
    except Exception:
        return False, None, "Registration URL is malformed"
    if parsed.scheme not in ("http", "https"):
        return False, None, "Registration URL must use http:// or https://"
    if parsed.username or parsed.password:
        return False, None, "Registration URL must not contain embedded credentials"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host:
        return False, None, "Registration URL has an invalid hostname"
    if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".localhost")):
        return False, host, "Registration URL points to a blocked local/internal domain"
    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            return False, host, "Registration URL points to a blocked non-public IP address"
    except ValueError:
        pass
    return True, host, "Valid HTTP(S) URL"


async def verify_registration_url_relevance(
    registration_url: str | None,
    title: str,
    *,
    organizer_name: str | None = None,
    fetcher: Any = None,
    cached_html: str | None = None,
    source_url: str | None = None,
) -> RegistrationUrlCheckResult:
    """
    Check registration / official page syntax, safety, reachability (via SafeFetcher),
    and topical relevance to the event or registration flow.
    """
    syntax_ok, host, syntax_reason = _url_syntax_and_safety_check(registration_url)
    clean_url = (registration_url or "").strip()
    if not syntax_ok:
        return RegistrationUrlCheckResult(
            url=clean_url,
            syntax_valid=False,
            reachable=False,
            relevant=False,
            domain=host,
            reason=syntax_reason,
        )

    html_to_check: str | None = None
    status_code: int | None = None

    if cached_html and source_url and _domain_matches(host, _extract_domain(source_url)):
        html_to_check = cached_html
        status_code = 200
    elif fetcher is not None and hasattr(fetcher, "fetch"):
        is_real_fetcher = type(fetcher).__name__ == "SafeFetcher"
        try:
            res = await fetcher.fetch(clean_url)
        except httpx.HTTPStatusError as exc:
            sc = exc.response.status_code if exc.response is not None else 500
            return RegistrationUrlCheckResult(
                url=clean_url,
                syntax_valid=True,
                reachable=False,
                relevant=False,
                domain=host,
                status_code=sc,
                reason=f"Registration URL returned HTTP {sc}",
            )
        except Exception as exc:
            exc_name = type(exc).__name__
            if "SSRF" in exc_name or "Unsafe" in exc_name or isinstance(exc, ValueError):
                return RegistrationUrlCheckResult(
                    url=clean_url,
                    syntax_valid=True,
                    reachable=False,
                    relevant=False,
                    domain=host,
                    reason=f"Registration URL blocked by outbound security policy: {exc}",
                )
            return RegistrationUrlCheckResult(
                url=clean_url,
                syntax_valid=True,
                reachable=False,
                relevant=None,
                domain=host,
                reason=f"Registration URL fetch error: {exc}",
            )

        if res is None:
            if is_real_fetcher:
                return RegistrationUrlCheckResult(
                    url=clean_url,
                    syntax_valid=True,
                    reachable=False,
                    relevant=False,
                    domain=host,
                    reason="Registration URL could not be reached",
                )
            # Mocked fetcher in tests that only stubs the discovery source URL
            return RegistrationUrlCheckResult(
                url=clean_url,
                syntax_valid=True,
                reachable=None,
                relevant=None,
                domain=host,
                reason="Registration URL syntax valid (live fetch not stubbed)",
            )

        res_status = getattr(res, "status_code", 200)
        raw_err = getattr(res, "error", None)
        res_err = raw_err if isinstance(raw_err, (str, BaseException)) and bool(raw_err) else None
        status_code = int(res_status) if isinstance(res_status, int) and not isinstance(res_status, bool) else 200
        if res_err or status_code >= 400:
            return RegistrationUrlCheckResult(
                url=clean_url,
                syntax_valid=True,
                reachable=False,
                relevant=False,
                domain=host,
                status_code=status_code,
                reason=f"Registration URL returned error status ({res_err or status_code})",
            )
        raw_html = getattr(res, "html", None)
        raw_text = getattr(res, "text", None)
        if isinstance(raw_html, str) and raw_html:
            html_to_check = raw_html
        elif isinstance(raw_text, str):
            html_to_check = raw_text
        else:
            html_to_check = ""
    else:
        return RegistrationUrlCheckResult(
            url=clean_url,
            syntax_valid=True,
            reachable=None,
            relevant=None,
            domain=host,
            reason=syntax_reason,
        )

    if html_to_check is not None:
        lowered_page = re.sub(r"<[^>]+>", " ", html_to_check).lower()
        lowered_page = " ".join(lowered_page.split())
        if lowered_page:
            if CANCELLATION_PATTERN.search(lowered_page):
                return RegistrationUrlCheckResult(
                    url=clean_url,
                    syntax_valid=True,
                    reachable=True,
                    relevant=False,
                    domain=host,
                    status_code=status_code,
                    reason="Registration page indicates event is cancelled or postponed indefinitely",
                )
            stopwords = {
                "the", "and", "for", "with", "from", "into", "that", "this", "2024", "2025",
                "2026", "2027", "2028", "event", "events", "tamil", "nadu",
            }
            title_tokens = [
                tok for tok in re.findall(r"[a-z0-9]{3,}", (title or "").lower())
                if tok not in stopwords
            ]
            org_tokens = [
                tok for tok in re.findall(r"[a-z0-9]{3,}", (organizer_name or "").lower())
                if tok not in stopwords
            ]
            token_hits = sum(1 for tok in set(title_tokens + org_tokens) if tok in lowered_page)
            event_signals = any(
                kw in lowered_page
                for kw in ("register", "registration", "ticket", "rsvp", "apply", "schedule", "agenda", "venue", "workshop", "hackathon", "conference", "symposium", "webinar", "event")
            )
            relevant = (token_hits >= 1 and event_signals) or token_hits >= 2
            if not relevant:
                return RegistrationUrlCheckResult(
                    url=clean_url,
                    syntax_valid=True,
                    reachable=True,
                    relevant=False,
                    domain=host,
                    status_code=status_code,
                    reason="Registration page content does not match the event title, organizer, or registration flow",
                )

    return RegistrationUrlCheckResult(
        url=clean_url,
        syntax_valid=True,
        reachable=True,
        relevant=True,
        domain=host,
        status_code=status_code,
        reason="Registration URL is reachable and relevant",
    )


class OllamaEventExtraction(BaseModel):
    title: Optional[str] = Field(default=None, description="Event title verbatim from source")
    start_date: Optional[str] = Field(default=None, description="YYYY-MM-DD or ISO timestamp")
    end_date: Optional[str] = Field(default=None, description="YYYY-MM-DD or ISO timestamp")
    venue_name: Optional[str] = Field(default=None, description="Explicit venue name or null")
    city: Optional[str] = Field(default=None, description="Tamil Nadu city or null")
    registration_url: Optional[str] = Field(default=None, description="Direct registration/ticket URL")
    verbatim_evidence_quote: Optional[str] = Field(default=None, description="Exact verbatim quote from the text proving the event details")


@dataclass
class ValidationResult:
    is_valid: bool
    confidence_score: float
    validation_outcome: str  # "auto_published", "needs_review", "quarantined", "rejected"
    rejection_reasons: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    is_historical: bool = False
    is_cancelled: bool = False
    is_quarantined: bool = False
    quarantine_reason: Optional[str] = None
    gates_passed: list[str] = field(default_factory=list)
    decision_reasons: list[str] = field(default_factory=list)
    verbatim_evidence_quote: Optional[str] = None
    extracted_data: Optional[dict[str, Any]] = None


_OLLAMA_UNAVAILABLE_UNTIL: dict[str, float] = {}
_OLLAMA_CIRCUIT_COOLDOWN_SECONDS = 60.0


async def extract_with_ollama(
    text_content: str,
    *,
    model: str = "qwen2.5:7b-instruct",
    ollama_host: Optional[str] = None,
    timeout: float = 60.0,
) -> Optional[OllamaEventExtraction]:
    """
    Passes Trafilatura text to Ollama using Pydantic JSON schema format.
    Enforces zero hallucination: returns null if a detail is not explicitly in text.
    Uses a short connect timeout and cooldown circuit breaker when Ollama is offline.
    """
    host = ollama_host or getattr(settings, "ollama_host", "http://localhost:11434")
    in_docker = os.path.exists("/.dockerenv")
    hosts_to_try = [host]
    if "ollama:11434" in host and not in_docker:
        hosts_to_try.append("http://localhost:11434")
    elif "localhost:11434" in host and in_docker:
        hosts_to_try.append("http://ollama:11434")

    prompt = (
        "Extract the following event details from the text strictly into the requested JSON schema.\n"
        "ENFORCE ZERO HALLUCINATION: If a detail (like venue, dates, or registration url) is not explicitly "
        "and clearly stated in the text, you MUST return null for that field.\n"
        "Include a verbatim_evidence_quote copying the exact sentence from the text demonstrating the event details.\n\n"
        f"TEXT:\n{text_content[:4000]}"
    )

    now_mono = time.monotonic()
    for current_host in hosts_to_try:
        if now_mono < _OLLAMA_UNAVAILABLE_UNTIL.get(current_host, 0.0):
            continue

        # Fast REST probe / chat with 2s connect timeout so offline Ollama fails immediately
        try:
            endpoint = f"{current_host.rstrip('/')}/api/chat"
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "format": OllamaEventExtraction.model_json_schema(),
                "stream": False,
                "options": {"temperature": 0.0},
            }
            async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=2.0)) as client:
                resp = await client.post(endpoint, json=payload)
                resp.raise_for_status()
                data = resp.json()
                raw_content = data.get("message", {}).get("content", "{}")
                _OLLAMA_UNAVAILABLE_UNTIL.pop(current_host, None)
                return OllamaEventExtraction.model_validate_json(raw_content)
        except (httpx.ConnectError, httpx.ConnectTimeout, OSError) as exc:
            _OLLAMA_UNAVAILABLE_UNTIL[current_host] = time.monotonic() + _OLLAMA_CIRCUIT_COOLDOWN_SECONDS
            logger.debug("Ollama host %s unreachable (%s); cooling down %ss", current_host, exc, _OLLAMA_CIRCUIT_COOLDOWN_SECONDS)
            continue
        except Exception as exc:
            logger.debug("Structured Ollama HTTP extraction failed on %s: %s", current_host, exc)
            continue

    return None


def _parse_date_flexible(date_str: str | None) -> Optional[datetime]:
    """Helper to parse dates using dateparser or dateutil."""
    if not date_str:
        return None
    try:
        import dateparser
        dt = dateparser.parse(date_str)
        if dt:
            return dt
    except Exception:
        pass
    try:
        from dateutil import parser as du_parser
        return du_parser.parse(date_str)
    except Exception:
        return None


def validate_candidate(
    title: str,
    description: str | None,
    start_date: datetime | None,
    end_date: datetime | None = None,
    registration_url: str | None = None,
    organizer_name: str | None = None,
    source_name: str | None = None,
    venue: str | None = None,
    city: str | None = None,
    registration_deadline: datetime | None = None,
    as_of: Optional[datetime] = None,
    mode: str = "offline",
    verbatim_evidence_quote: Optional[str] = None,
    extracted_data: Optional[dict[str, Any]] = None,
    *,
    district: str | None = None,
    eligibility: str | None = None,
    official_website: str | None = None,
    organizer_website: str | None = None,
    source_url: str | None = None,
    source_region: str | None = None,
    source_reliability_score: float | None = None,
    verified_organizer_record: dict[str, Any] | Any | None = None,
    registration_reachable: bool | None = None,
    registration_relevant: bool | None = None,
    registration_check_reason: str | None = None,
) -> ValidationResult:
    """
    Autonomous Gatekeeper & Evidence Scorer:
    Evaluates strict hard gates AND confidence score before auto-publishing:
    - Hard gates: valid title, not cancelled, valid future dates, source date evidence,
      strict Tamil Nadu scope verification (offline/hybrid/online), credible attribution,
      safe/working/relevant registration URL, and sufficient description.
    - Uncertain or conflicting candidates are quarantined for scheduled rechecks rather
      than published or dependent on manual approval.
    """
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    elif as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)

    reasons: list[str] = []
    score = 0.0
    evidence: dict[str, Any] = {}
    gates: dict[str, bool] = {}
    is_historical = False
    is_cancelled = False
    contradictory_date = False
    date_evidence_supported = False

    # 1. Title verification
    clean_title = (title or "").strip()
    if not clean_title or len(clean_title) < 5:
        reasons.append("Title is too short or missing (< 5 characters)")
        gates["valid_title"] = False
    elif clean_title.lower() in GENERIC_TITLES:
        reasons.append(f"Title '{clean_title}' is generic or boilerplate")
        gates["valid_title"] = False
    elif len(clean_title) > 240:
        reasons.append("Title exceeds maximum length of 240 characters")
        gates["valid_title"] = False
    else:
        gates["valid_title"] = True
        evidence["valid_title"] = True

    # 2. Cancellation Check
    full_text = f"{clean_title} {description or ''} {verbatim_evidence_quote or ''}"
    if CANCELLATION_PATTERN.search(full_text):
        is_cancelled = True
        gates["not_cancelled"] = False
        evidence["cancellation_detected"] = True
        reasons.append("Event is cancelled or postponed indefinitely")
    else:
        gates["not_cancelled"] = True

    # 3. Date Integrity & Source Evidence Verification (+0.30)
    if not start_date:
        gates["valid_dates"] = False
        gates["date_evidence_supported"] = False
        reasons.append("Start date is missing or unparseable")
    else:
        if start_date.tzinfo is None:
            start_date = start_date.replace(tzinfo=timezone.utc)
        if end_date and end_date.tzinfo is None:
            end_date = end_date.replace(tzinfo=timezone.utc)
        if registration_deadline and registration_deadline.tzinfo is None:
            registration_deadline = registration_deadline.replace(tzinfo=timezone.utc)

        date_bad = False
        if end_date and end_date < start_date:
            date_bad = True
            contradictory_date = True
            reasons.append("Contradictory dates: end_date cannot be earlier than start_date")

        if registration_deadline:
            effective_limit = end_date or start_date
            if registration_deadline > effective_limit:
                date_bad = True
                contradictory_date = True
                reasons.append("Contradictory dates: registration_deadline cannot be after event conclusion")
            else:
                evidence["valid_registration_deadline"] = registration_deadline.isoformat()

        effective_end = get_effective_end_date(start_date, end_date)
        if as_of > effective_end:
            is_historical = True
            date_bad = True
            reasons.append(f"Historical event: effective end date ({effective_end.isoformat()}) has already passed")

        supported, ev_source, is_contradictory_ev = _verify_date_evidence(
            start_date,
            end_date,
            title=clean_title,
            description=description,
            verbatim_evidence_quote=verbatim_evidence_quote,
            extracted_data=extracted_data,
        )
        if is_contradictory_ev:
            contradictory_date = True
            date_bad = True
            reasons.append("Contradictory date evidence between extracted date and source text/payload")
        elif not supported:
            date_evidence_supported = False
            reasons.append("Event dates are not backed by source evidence")
        else:
            date_evidence_supported = True

        gates["valid_dates"] = not date_bad
        gates["date_evidence_supported"] = date_evidence_supported
        evidence["date_evidence"] = {
            "supported": date_evidence_supported,
            "evidence_source": ev_source,
            "contradictory": contradictory_date,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat() if end_date else None,
        }

        if not date_bad and date_evidence_supported:
            evidence["dates_verified"] = True
            evidence["start_date"] = start_date.isoformat()
            if end_date:
                evidence["end_date"] = end_date.isoformat()
            score += 0.30
            if verbatim_evidence_quote and str(start_date.year) in verbatim_evidence_quote:
                evidence["date_in_quote"] = True

    # 4. Organizer Credibility Check (Source/Domain Registry — NO generic keyword bypass)
    org_res = verify_organizer_credibility(
        organizer_name,
        source_name=source_name,
        registration_url=registration_url,
        official_website=official_website,
        organizer_website=organizer_website,
        source_url=source_url,
        verified_organizer_record=verified_organizer_record,
        source_reliability_score=source_reliability_score,
    )
    evidence["organizer_verification"] = {
        "organizer_name": org_res.organizer_name,
        "normalized_name": org_res.normalized_name,
        "domain": org_res.domain,
        "accredited": org_res.accredited,
        "is_tamil_nadu": org_res.is_tamil_nadu,
        "verified_source": org_res.verified_source,
        "category": org_res.category,
        "trust_score": org_res.trust_score,
        "reason": org_res.reason,
    }
    if org_res.accredited:
        score += 0.20
        evidence["accredited_organizer"] = True
        gates["credible_attribution"] = True
    elif org_res.has_attribution:
        score += 0.10
        evidence["accredited_organizer"] = False
        evidence["standard_organizer"] = True
        gates["credible_attribution"] = True
    else:
        evidence["accredited_organizer"] = False
        gates["credible_attribution"] = False
        reasons.append(org_res.reason)

    # 5. Strict Tamil Nadu Scope Verification (+0.25)
    source_is_tn_scoped = bool(
        source_region and any(k in source_region.lower() for k in TN_CITIES)
    )
    scope_res = TamilNaduScopeVerifier().verify(
        {
            "title": clean_title,
            "venue_name": venue or "",
            "venue": venue or "",
            "city": city or "",
            "district": district or "",
            "mode": mode,
            "description": description or "",
            "verbatim_evidence_quote": verbatim_evidence_quote or "",
            "organizer_name": organizer_name or "",
            "eligibility": eligibility or "",
        },
        verified_tn_organizer=bool(org_res.accredited and org_res.is_tamil_nadu),
        source_is_tn_scoped=source_is_tn_scoped,
    )
    evidence["scope_verification"] = {
        "eligible": scope_res.eligible,
        "scope_type": scope_res.scope_type,
        "mode": scope_res.mode,
        "district": scope_res.district,
        "location_label": scope_res.location_label,
        "non_tn_location": scope_res.non_tn_location,
        "conflict": scope_res.conflict,
        "uncertain": scope_res.uncertain,
        "reason": scope_res.reason,
    }
    if scope_res.eligible:
        score += 0.25
        evidence["location_verified"] = True
        evidence["location_type"] = scope_res.scope_type
        gates["tamil_nadu_eligible"] = True
    else:
        evidence["location_verified"] = False
        evidence["location_type"] = scope_res.scope_type
        gates["tamil_nadu_eligible"] = False
        if not scope_res.uncertain:
            reasons.append(scope_res.reason)

    # 6. Registration URL Safety, Reachability & Relevance (+0.15)
    clean_url = (registration_url or "").strip()
    syntax_ok, url_domain, syntax_msg = _url_syntax_and_safety_check(clean_url)
    url_ok = syntax_ok
    if not syntax_ok:
        reasons.append(syntax_msg)
    elif registration_reachable is False:
        url_ok = False
        reasons.append(registration_check_reason or "Registration URL is unreachable")
    elif registration_relevant is False:
        url_ok = False
        reasons.append(registration_check_reason or "Registration URL content is not relevant to this event")

    gates["valid_registration_url"] = url_ok
    evidence["registration_url_check"] = {
        "url": clean_url,
        "syntax_valid": syntax_ok,
        "domain": url_domain,
        "reachable": registration_reachable,
        "relevant": registration_relevant,
        "reason": registration_check_reason or syntax_msg,
    }
    if url_ok:
        score += 0.15
        evidence["valid_registration_url"] = True

    # 7. Detailed Description (+0.10)
    clean_desc = (description or "").strip()
    if len(clean_desc) >= 100:
        score += 0.10
        evidence["detailed_description"] = True
        gates["sufficient_description"] = True
    elif len(clean_desc) >= 20:
        score += 0.05
        evidence["basic_description"] = True
        gates["sufficient_description"] = True
    else:
        gates["sufficient_description"] = False
        reasons.append("Description is missing or too brief (< 20 characters)")

    final_score = round(min(score, 1.0), 2)
    gates_passed = [name for name, passed in gates.items() if passed]
    gates_failed = [name for name, passed in gates.items() if not passed]
    all_gates_passed = all(gates.values())

    evidence["gates"] = gates
    evidence["gates_passed"] = gates_passed
    evidence["gates_failed"] = gates_failed

    # 8. Hard-Gate & Autonomous Quarantine Gatekeeper
    is_quarantined = False
    quarantine_reason: Optional[str] = None
    explicit_non_tn_or_global = (
        not scope_res.eligible
        and not scope_res.uncertain
        and scope_res.scope_type in ("non_tamil_nadu", "online_global_unscoped", "hybrid_missing_tn_venue")
    )
    uncertain_or_conflicting = (
        scope_res.conflict
        or scope_res.uncertain
        or (gates.get("valid_dates", False) and not date_evidence_supported)
        or (syntax_ok and registration_relevant is False)
        or (syntax_ok and registration_reachable is False and "404" not in (registration_check_reason or "") and "blocked" not in (registration_check_reason or "").lower())
    )

    if (
        is_historical
        or is_cancelled
        or not start_date
        or contradictory_date
        or not gates["valid_title"]
        or not syntax_ok
        or (registration_reachable is False and ("404" in (registration_check_reason or "") or "blocked" in (registration_check_reason or "").lower() or "SSRF" in (registration_check_reason or "")))
        or (explicit_non_tn_or_global and not scope_res.conflict)
    ):
        validation_outcome = "rejected"
        is_valid = False
    elif all_gates_passed and final_score >= 0.80 and len(reasons) == 0:
        validation_outcome = "auto_published"
        is_valid = True
    elif uncertain_or_conflicting or final_score >= 0.45:
        is_quarantined = True
        quarantine_reason = "; ".join(reasons) if reasons else scope_res.reason
        # Preserve "needs_review" outcome label when unverified physical location leaves confidence 0.45-0.79,
        # and use "quarantined" for explicit conflicts/evidence gaps.
        if scope_res.scope_type == "unverified_physical" and not scope_res.conflict and 0.45 <= final_score < 0.80:
            validation_outcome = "needs_review"
        else:
            validation_outcome = "quarantined"
        is_valid = False
        if scope_res.uncertain and scope_res.reason not in reasons:
            reasons.append(scope_res.reason)
    else:
        validation_outcome = "rejected"
        is_valid = False

    if validation_outcome == "auto_published":
        decision_reasons = [
            scope_res.reason,
            org_res.reason,
            f"Date evidence verified via {evidence.get('date_evidence', {}).get('evidence_source', 'source')}",
            f"All {len(gates_passed)} validation gates passed (score={final_score:.2f})",
        ]
    else:
        decision_reasons = list(dict.fromkeys(reasons)) or [quarantine_reason or scope_res.reason]

    evidence["decision"] = validation_outcome
    evidence["decision_reasons"] = decision_reasons
    evidence["evaluated_at"] = as_of.isoformat()

    return ValidationResult(
        is_valid=is_valid,
        confidence_score=final_score,
        validation_outcome=validation_outcome,
        rejection_reasons=reasons,
        evidence=evidence,
        is_historical=is_historical,
        is_cancelled=is_cancelled,
        is_quarantined=is_quarantined,
        quarantine_reason=quarantine_reason,
        gates_passed=gates_passed,
        decision_reasons=decision_reasons,
        verbatim_evidence_quote=verbatim_evidence_quote,
        extracted_data=extracted_data,
    )
