"""Multi-source orchestrator for a single historical year.

Priority order: NSE -> SEBI -> BSE -> AIBI.
Merges corroborating candidates into canonical ``IpoRecord`` objects while
preserving raw payloads and per-source references.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterable, Optional

from ..dedup import normalize_company_key
from ..http import RateLimitedClient
from ..models import IpoRecord
from ..storage import save_raw_payload
from .aibi import AibiHistoricalCollector
from .base import (
    HistoricalIssueCandidate,
    candidate_to_record,
    merge_candidate_into_record,
)
from .bse import BseHistoricalCollector
from .nse import NseHistoricalCollector
from .sebi import SebiHistoricalCollector

log = logging.getLogger(__name__)

DEFAULT_COLLECTORS = (
    NseHistoricalCollector(),
    SebiHistoricalCollector(),
    BseHistoricalCollector(),
    AibiHistoricalCollector(),
)


def _match_key(cand: HistoricalIssueCandidate) -> str:
    if cand.isin:
        return f"isin:{cand.isin.strip().upper()}"
    return f"name:{cand.year}:{normalize_company_key(cand.company_name)}"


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

    records_by_key: dict[str, IpoRecord] = {}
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

        key = _match_key(cand)
        if key not in records_by_key:
            records_by_key[key] = candidate_to_record(
                cand, now_iso=now_iso, raw_payload_path=raw_path
            )
        else:
            merge_candidate_into_record(
                records_by_key[key], cand, now_iso=now_iso, raw_payload_path=raw_path
            )

    return list(records_by_key.values()), len(all_candidates)
