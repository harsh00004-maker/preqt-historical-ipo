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
    FinancialRow,
    IpoRecord,
    IpoStatus,
    IssueType,
    Money,
    ObjectOfIssue,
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
    issue_type: Optional[IssueType] = None
    open_date: Optional[str] = None
    close_date: Optional[str] = None
    allotment_date: Optional[str] = None
    refund_date: Optional[str] = None
    credit_date: Optional[str] = None
    listing_date: Optional[str] = None
    issue_size_cr: Optional[float] = None
    fresh_issue_size_cr: Optional[float] = None
    offer_for_sale_size_cr: Optional[float] = None
    price_band_low: Optional[float] = None
    price_band_high: Optional[float] = None
    issue_price_final: Optional[float] = None
    listing_price: Optional[float] = None
    listing_gain_pct: Optional[float] = None
    listing_day_close: Optional[float] = None
    face_value: Optional[float] = None
    lot_size: Optional[int] = None
    qib_reservation: Optional[float] = None
    nii_reservation: Optional[float] = None
    retail_reservation: Optional[float] = None
    employee_reservation: Optional[float] = None
    incorporation_year: Optional[int] = None
    registered_office: Optional[str] = None
    company_website: Optional[str] = None
    company_about: Optional[str] = None
    industry: Optional[str] = None
    promoters: list[str] = field(default_factory=list)
    pre_issue_promoter_holding: Optional[float] = None
    post_issue_promoter_holding: Optional[float] = None
    objects_of_issue: list[ObjectOfIssue] = field(default_factory=list)
    financials: list[FinancialRow] = field(default_factory=list)
    isin: Optional[str] = None
    exchange_symbol: Optional[str] = None
    listed_at: list[Exchange] = field(default_factory=list)
    lead_managers: list[str] = field(default_factory=list)
    registrar: Optional[str] = None
    market_maker: Optional[str] = None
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
    cleaned = re.sub(r"[₹,\s]|Rs\.?|Cr\.?|Crores?", "", str(raw), flags=re.IGNORECASE).strip()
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
        issue_type=_prov(cand.issue_type, src),
        open_date=_prov(cand.open_date, src),
        close_date=_prov(cand.close_date, src),
        allotment_date=_prov(cand.allotment_date, src),
        refund_date=_prov(cand.refund_date, src),
        credit_date=_prov(cand.credit_date, src),
        listing_date=_prov(cand.listing_date, src),
        price_band_low=_prov(cand.price_band_low, src),
        price_band_high=_prov(cand.price_band_high, src),
        issue_price_final=_prov(cand.issue_price_final, src),
        listing_price=_prov(cand.listing_price, src),
        listing_gain_pct=_prov(cand.listing_gain_pct, src),
        listing_day_close=_prov(cand.listing_day_close, src),
        face_value=_prov(cand.face_value, src),
        lot_size=_prov(cand.lot_size, src),
        issue_size_total=_money_prov(cand.issue_size_cr, src),
        fresh_issue_size=_money_prov(cand.fresh_issue_size_cr, src),
        offer_for_sale_size=_money_prov(cand.offer_for_sale_size_cr, src),
        qib_reservation=_prov(cand.qib_reservation, src),
        nii_reservation=_prov(cand.nii_reservation, src),
        retail_reservation=_prov(cand.retail_reservation, src),
        employee_reservation=_prov(cand.employee_reservation, src),
        incorporation_year=_prov(cand.incorporation_year, src),
        registered_office=_prov(cand.registered_office, src),
        company_website=_prov(cand.company_website, src),
        company_about=_prov(cand.company_about, src),
        industry=_prov(cand.industry, src),
        promoters=_prov(cand.promoters or None, src),
        pre_issue_promoter_holding=_prov(cand.pre_issue_promoter_holding, src),
        post_issue_promoter_holding=_prov(cand.post_issue_promoter_holding, src),
        objects_of_issue=_prov(cand.objects_of_issue or None, src),
        financials=_prov(cand.financials or None, src),
        listed_at=_prov(cand.listed_at or None, src),
        lead_managers=_prov(raw_lms or None, src),
        registrar=_prov(cand.registrar, src),
        market_maker=_prov(cand.market_maker, src),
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

    # RHP takes precedence over an earlier DRHP from SEBI
    cand_is_rhp = src == "sebi" and any(dt == "RHP" for dt, _ in cand.documents)
    rec_has_rhp = any(d.doc_type == "RHP" for d in (rec.documents.value or []))
    prefer_rhp_override = cand_is_rhp and not rec_has_rhp

    # Fill missing scalar slots or log cross-source conflicts (or upgrade DRHP -> RHP)
    scalar_map = [
        ("issue_type", cand.issue_type),
        ("open_date", cand.open_date),
        ("close_date", cand.close_date),
        ("allotment_date", cand.allotment_date),
        ("refund_date", cand.refund_date),
        ("credit_date", cand.credit_date),
        ("listing_date", cand.listing_date),
        ("price_band_low", cand.price_band_low),
        ("price_band_high", cand.price_band_high),
        ("issue_price_final", cand.issue_price_final),
        ("listing_price", cand.listing_price),
        ("listing_gain_pct", cand.listing_gain_pct),
        ("listing_day_close", cand.listing_day_close),
        ("face_value", cand.face_value),
        ("lot_size", cand.lot_size),
        ("qib_reservation", cand.qib_reservation),
        ("nii_reservation", cand.nii_reservation),
        ("retail_reservation", cand.retail_reservation),
        ("employee_reservation", cand.employee_reservation),
        ("incorporation_year", cand.incorporation_year),
        ("registered_office", cand.registered_office),
        ("company_website", cand.company_website),
        ("company_about", cand.company_about),
        ("industry", cand.industry),
        ("pre_issue_promoter_holding", cand.pre_issue_promoter_holding),
        ("post_issue_promoter_holding", cand.post_issue_promoter_holding),
        ("registrar", cand.registrar),
        ("market_maker", cand.market_maker),
    ]
    for attr, new_val in scalar_map:
        if new_val is None:
            continue
        slot = getattr(rec, attr)
        if slot.value is None or (prefer_rhp_override and slot.source == "sebi"):
            setattr(rec, attr, _prov(new_val, src))
        else:
            check_cross_source_conflict(rec, attr, slot.value, new_val, src)

    for attr, cr_val in (
        ("issue_size_total", cand.issue_size_cr),
        ("fresh_issue_size", cand.fresh_issue_size_cr),
        ("offer_for_sale_size", cand.offer_for_sale_size_cr),
    ):
        if cr_val is not None:
            slot = getattr(rec, attr)
            if slot.value is None or (prefer_rhp_override and slot.source == "sebi"):
                setattr(rec, attr, _money_prov(cr_val, src))

    for list_attr, list_val in (
        ("promoters", cand.promoters),
        ("objects_of_issue", cand.objects_of_issue),
        ("financials", cand.financials),
    ):
        if list_val:
            slot = getattr(rec, list_attr)
            if not slot.value or (prefer_rhp_override and slot.source == "sebi"):
                setattr(rec, list_attr, _prov(list_val, src))

    # Merge exchanges
    if cand.listed_at:
        existing_ex = set(rec.listed_at.value or [])
        merged_ex = list(dict.fromkeys([*(rec.listed_at.value or []), *cand.listed_at]))
        if merged_ex and set(merged_ex) != existing_ex:
            rec.listed_at = _prov(merged_ex, rec.listed_at.source if existing_ex else src)

    # Merge documents (keep RHP documents first)
    if cand.documents:
        existing_docs = rec.documents.value or []
        seen_urls = {d.url for d in existing_docs}
        new_docs = [Document(doc_type=dt, url=u) for dt, u in cand.documents if u and u not in seen_urls]
        if new_docs:
            combined_docs = existing_docs + new_docs
            combined_docs.sort(key=lambda d: 0 if d.doc_type == "RHP" else 1)
            rec.documents = _prov(combined_docs, rec.documents.source if existing_docs else src)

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
