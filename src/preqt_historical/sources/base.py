"""Base models and canonical conversion helpers for historical source collectors."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Protocol

from slugify import slugify

from ..dedup import normalize_company_key
from ..http import RateLimitedClient
from ..merchant_banker import build_assignment, split_merchant_bankers
from ..models import (
    BoardType,
    Document,
    Exchange,
    IpoRecord,
    IpoStatus,
    Money,
    Provenanced,
    SourceName,
    SourceReference,
)
from ..validator import check_cross_source_conflict

_CR_IN_RUPEES = 1e7


@dataclass
class HistoricalIssueCandidate:
    """Normalized discovery/detail output from a single historical source."""

    company_name: str
    year: int
    source: SourceName
    source_identifier: str
    source_url: str
    board_type: BoardType = BoardType.UNKNOWN
    status: IpoStatus = IpoStatus.LISTED
    open_date: Optional[str] = None
    close_date: Optional[str] = None
    listing_date: Optional[str] = None
    issue_size_cr: Optional[float] = None
    price_band_low: Optional[float] = None
    price_band_high: Optional[float] = None
    issue_price_final: Optional[float] = None
    face_value: Optional[float] = None
    lot_size: Optional[int] = None
    isin: Optional[str] = None
    exchange_symbol: Optional[str] = None
    listed_at: list[Exchange] = field(default_factory=list)
    lead_managers: list[str] = field(default_factory=list)
    registrar: Optional[str] = None
    documents: list[tuple[str, str]] = field(default_factory=list)  # (doc_type, url)
    raw_payload: Optional[str | bytes] = None
    raw_ext: str = "json"
    extras: dict[str, Any] = field(default_factory=dict)


class SourceCollector(Protocol):
    name: SourceName

    def discover_year(self, http: RateLimitedClient, year: int) -> list[HistoricalIssueCandidate]:
        ...


def parse_iso_date(raw: Optional[str]) -> Optional[str]:
    """Best-effort parse of common Indian date formats into YYYY-MM-DD."""
    if not raw:
        return None
    s = re.sub(r"\s+", " ", str(raw).strip())
    if not s or s.lower() in {"-", "na", "n/a", "nil"}:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        return s[:10]
    for fmt in (
        "%d-%b-%Y",
        "%d %b %Y",
        "%d-%B-%Y",
        "%d %B %Y",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%b %d, %Y",
        "%B %d, %Y",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    cleaned = re.sub(r"[₹Rs.,\s]|Cr\.?|Crores?", "", str(raw), flags=re.IGNORECASE).strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def make_canonical_ipo_id(candidate: HistoricalIssueCandidate) -> str:
    """Deterministic canonical ID compatible with Preqt ``ipo_id`` string PK."""
    if candidate.isin:
        return f"hist-{candidate.isin.strip().upper()}"
    key = normalize_company_key(candidate.company_name) or slugify(candidate.company_name)
    digest = hashlib.sha1(f"{candidate.year}:{key}".encode("utf-8")).hexdigest()[:10]
    return f"hist-{candidate.year}-{digest}"


def _prov(val: Any, source: SourceName) -> Provenanced:
    if val is None or val == [] or val == "":
        return Provenanced.empty()
    return Provenanced(value=val, source=source, confidence=0.9)


def _money_prov(cr: Optional[float], source: SourceName) -> Provenanced[Money]:
    if cr is None:
        return Provenanced.empty()
    return Provenanced(
        value=Money(amount=cr * _CR_IN_RUPEES, raw=f"₹{cr} Cr"),
        source=source,
        confidence=0.9,
    )


def candidate_to_record(
    cand: HistoricalIssueCandidate,
    *,
    now_iso: str,
    raw_payload_path: Optional[str] = None,
) -> IpoRecord:
    """Convert a ``HistoricalIssueCandidate`` into a canonical ``IpoRecord``."""
    ipo_id = make_canonical_ipo_id(cand)
    slug = slugify(cand.company_name) or ipo_id
    src = cand.source

    raw_lms: list[str] = []
    for lm in cand.lead_managers:
        raw_lms.extend(split_merchant_bankers(lm))

    assignments = [
        build_assignment(
            lm,
            source=src,
            source_url=cand.source_url,
            source_identifier=cand.source_identifier,
        )
        for lm in raw_lms
    ]
    docs = [Document(doc_type=dt, url=u) for dt, u in cand.documents if u]

    return IpoRecord.build(
        ipo_id=ipo_id,
        company_name=cand.company_name.strip(),
        slug=slug,
        detail_url=cand.source_url,
        board_type=cand.board_type,
        scraped_at=now_iso,
        issue_year=cand.year,
        isin=cand.isin,
        exchange_symbol=cand.exchange_symbol,
        status=_prov(cand.status, src),
        open_date=_prov(cand.open_date, src),
        close_date=_prov(cand.close_date, src),
        listing_date=_prov(cand.listing_date, src),
        price_band_low=_prov(cand.price_band_low, src),
        price_band_high=_prov(cand.price_band_high, src),
        issue_price_final=_prov(cand.issue_price_final, src),
        face_value=_prov(cand.face_value, src),
        lot_size=_prov(cand.lot_size, src),
        issue_size_total=_money_prov(cand.issue_size_cr, src),
        listed_at=_prov(cand.listed_at or None, src),
        lead_managers=_prov(raw_lms or None, src),
        registrar=_prov(cand.registrar, src),
        documents=_prov(docs or None, src),
        source_references=[
            SourceReference(
                source=src,
                source_url=cand.source_url,
                source_identifier=cand.source_identifier,
                raw_payload_path=raw_payload_path,
                fetched_at=now_iso,
            )
        ],
        merchant_banker_assignments=assignments,
        extras={k: str(v) for k, v in cand.extras.items() if v is not None},
    )


def merge_candidate_into_record(
    rec: IpoRecord,
    cand: HistoricalIssueCandidate,
    *,
    now_iso: str,
    raw_payload_path: Optional[str] = None,
) -> None:
    """Merge an additional source candidate into an existing ``IpoRecord``."""
    src = cand.source
    rec.source_references.append(
        SourceReference(
            source=src,
            source_url=cand.source_url,
            source_identifier=cand.source_identifier,
            raw_payload_path=raw_payload_path,
            fetched_at=now_iso,
        )
    )

    if cand.isin and not rec.isin:
        rec.isin = cand.isin
    if cand.exchange_symbol and not rec.exchange_symbol:
        rec.exchange_symbol = cand.exchange_symbol
    if rec.board_type == BoardType.UNKNOWN and cand.board_type != BoardType.UNKNOWN:
        rec.board_type = cand.board_type

    # Fill missing scalar slots or log cross-source conflicts
    scalar_map = [
        ("open_date", cand.open_date),
        ("close_date", cand.close_date),
        ("listing_date", cand.listing_date),
        ("price_band_low", cand.price_band_low),
        ("price_band_high", cand.price_band_high),
        ("issue_price_final", cand.issue_price_final),
        ("face_value", cand.face_value),
        ("lot_size", cand.lot_size),
        ("registrar", cand.registrar),
    ]
    for attr, new_val in scalar_map:
        if new_val is None:
            continue
        slot = getattr(rec, attr)
        if slot.value is None:
            setattr(rec, attr, _prov(new_val, src))
        else:
            check_cross_source_conflict(rec, attr, slot.value, new_val, src)

    if cand.issue_size_cr is not None:
        if rec.issue_size_total.value is None:
            rec.issue_size_total = _money_prov(cand.issue_size_cr, src)

    # Merge exchanges
    if cand.listed_at:
        existing_ex = set(rec.listed_at.value or [])
        merged_ex = list(dict.fromkeys([*(rec.listed_at.value or []), *cand.listed_at]))
        if merged_ex and set(merged_ex) != existing_ex:
            rec.listed_at = _prov(merged_ex, rec.listed_at.source if existing_ex else src)

    # Merge documents
    if cand.documents:
        existing_docs = rec.documents.value or []
        seen_urls = {d.url for d in existing_docs}
        new_docs = [Document(doc_type=dt, url=u) for dt, u in cand.documents if u and u not in seen_urls]
        if new_docs:
            rec.documents = _prov(existing_docs + new_docs, rec.documents.source if existing_docs else src)

    # Merge Merchant Bankers (preserve all sources & raw names)
    raw_lms: list[str] = []
    for lm in cand.lead_managers:
        raw_lms.extend(split_merchant_bankers(lm))
    if raw_lms:
        existing_lms = list(rec.lead_managers.value or [])
        existing_lower = {x.lower() for x in existing_lms}
        for lm in raw_lms:
            if lm.lower() not in existing_lower:
                existing_lms.append(lm)
                existing_lower.add(lm.lower())
        rec.lead_managers = _prov(existing_lms, rec.lead_managers.source if rec.lead_managers.value else src)

        existing_assign = {(a.raw_name.lower(), a.source) for a in rec.merchant_banker_assignments}
        for lm in raw_lms:
            if (lm.lower(), src) not in existing_assign:
                rec.merchant_banker_assignments.append(
                    build_assignment(
                        lm,
                        source=src,
                        source_url=cand.source_url,
                        source_identifier=cand.source_identifier,
                    )
                )
