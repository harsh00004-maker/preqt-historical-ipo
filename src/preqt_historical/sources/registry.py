"""Multi-source orchestrator for a single historical year.

Default sources: SEBI -> BSE (detail page + PDF gap-filling).
Merges corroborating candidates into canonical ``IpoRecord`` objects while
preventing duplicate IPOs across ISIN, exchange symbol, normalized name, and fuzzy match.
"""
from __future__ import annotations

import logging
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable, Optional

from ..dedup import normalize_company_key
from ..http import RateLimitedClient
from ..models import IpoRecord
from ..storage import save_raw_payload
from .base import (
    HistoricalIssueCandidate,
    candidate_to_record,
    merge_candidate_into_record,
)
from .bse import BseHistoricalCollector
from .chittorgarh import ChittorgarhHistoricalCollector
from .sebi import SebiHistoricalCollector

log = logging.getLogger(__name__)

DEFAULT_COLLECTORS = (
    SebiHistoricalCollector(),
    BseHistoricalCollector(),
    ChittorgarhHistoricalCollector(),
)


def _find_matching_record(
    cand: HistoricalIssueCandidate,
    by_isin: dict[str, IpoRecord],
    by_symbol: dict[str, IpoRecord],
    by_name: dict[str, IpoRecord],
) -> Optional[IpoRecord]:
    if cand.isin:
        rec = by_isin.get(cand.isin.strip().upper())
        if rec is not None:
            return rec
    if cand.exchange_symbol:
        rec = by_symbol.get(cand.exchange_symbol.strip().upper())
        if rec is not None:
            return rec
    name_key = normalize_company_key(cand.company_name)
    if name_key:
        rec = by_name.get(name_key)
        if rec is not None:
            return rec
        if len(name_key) >= 5:
            for existing_key, existing_rec in by_name.items():
                if len(existing_key) >= 5 and SequenceMatcher(None, name_key, existing_key).ratio() >= 0.90:
                    return existing_rec
    return None


def _index_record(
    rec: IpoRecord,
    cand: HistoricalIssueCandidate,
    by_isin: dict[str, IpoRecord],
    by_symbol: dict[str, IpoRecord],
    by_name: dict[str, IpoRecord],
) -> None:
    if rec.isin:
        by_isin[rec.isin.strip().upper()] = rec
    if cand.isin:
        by_isin[cand.isin.strip().upper()] = rec
    if rec.exchange_symbol:
        by_symbol[rec.exchange_symbol.strip().upper()] = rec
    if cand.exchange_symbol:
        by_symbol[cand.exchange_symbol.strip().upper()] = rec
    nk_rec = normalize_company_key(rec.company_name)
    if nk_rec:
        by_name.setdefault(nk_rec, rec)
    nk_cand = normalize_company_key(cand.company_name)
    if nk_cand:
        by_name.setdefault(nk_cand, rec)


def collect_year(
    http: RateLimitedClient,
    year: int,
    *,
    raw_dir: Path,
    now_iso: str,
    sources: Optional[Iterable[str]] = None,
) -> tuple[list[IpoRecord], int]:
    """Discover and merge historical IPOs for ``year``.

    Returns ``(records, raw_discovered_count)``.
    """
    enabled = set(sources) if sources else None
    all_candidates: list[HistoricalIssueCandidate] = []

    for collector in DEFAULT_COLLECTORS:
        if enabled and collector.name not in enabled:
            continue
        all_candidates.extend(collector.discover_year(http, year))

    records: list[IpoRecord] = []
    by_isin: dict[str, IpoRecord] = {}
    by_symbol: dict[str, IpoRecord] = {}
    by_name: dict[str, IpoRecord] = {}

    for cand in all_candidates:
        raw_path: Optional[str] = None
        if cand.raw_payload is not None:
            saved = save_raw_payload(
                raw_dir,
                cand.source,
                year,
                cand.source_identifier,
                cand.raw_payload,
                ext=cand.raw_ext,
            )
            raw_path = str(saved)

        existing = _find_matching_record(cand, by_isin, by_symbol, by_name)
        if existing is None:
            rec = candidate_to_record(cand, now_iso=now_iso, raw_payload_path=raw_path)
            records.append(rec)
            _index_record(rec, cand, by_isin, by_symbol, by_name)
        else:
            merge_candidate_into_record(
                existing, cand, now_iso=now_iso, raw_payload_path=raw_path
            )
            _index_record(existing, cand, by_isin, by_symbol, by_name)

    return records, len(all_candidates)
