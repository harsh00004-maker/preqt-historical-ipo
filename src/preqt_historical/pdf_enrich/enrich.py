"""Orchestrator for enriching ``IpoRecord`` objects from any available PDF."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ..http import RateLimitedClient
from ..models import IpoRecord
from .extract import extract_extras, extract_fields
from .llm import extract_llm_sections
from .locate import download_pdf, locate_pdf_urls
from .merge import merge_into_record
from .parse import parse_pdf

log = logging.getLogger(__name__)


@dataclass
class EnrichResult:
    ipo_id: str
    pdf_used: Optional[str] = None
    doc_type: Optional[str] = None
    pages: int = 0
    filled: int = 0
    conflicts: int = 0
    status: str = "no_pdf"


def enrich_record(
    rec: IpoRecord,
    *,
    cache_dir: Path,
    http: Optional[RateLimitedClient] = None,
    use_llm: bool = False,
    api_key: str = "",
    llm_model: str = "claude-sonnet-4-6",
    max_pages: Optional[int] = None,
    allow_ocr: bool = True,
    max_ocr_pages: int = 25,
) -> EnrichResult:
    """Enrich ``rec`` in-place from any cached or downloadable PDF."""
    candidates = locate_pdf_urls(rec)
    if not candidates:
        return EnrichResult(ipo_id=rec.ipo_id, status="no_pdf")

    total_filled = 0
    total_conflicts = 0
    first_pdf: Optional[str] = None
    first_type: Optional[str] = None
    total_pages = 0

    for doc_type, url in candidates:
        pdf_path = download_pdf(url, cache_dir, http=http)
        if pdf_path is None:
            continue

        try:
            pp = parse_pdf(
                pdf_path,
                doc_type=doc_type,
                max_pages=max_pages,
                allow_ocr=allow_ocr,
                max_ocr_pages=max_ocr_pages,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("parse_pdf failed for %s (%s): %s", rec.ipo_id, url, exc)
            continue

        log.info("parsed %s (%d pages) for %s", doc_type, pp.num_pages, rec.company_name)

        if first_pdf is None:
            first_pdf = url
            first_type = doc_type
            total_pages = pp.num_pages

        target_fields = list(rec.still_missing) if rec.still_missing else None
        extracted = extract_fields(pp, target_fields=target_fields)
        extras = extract_extras(pp)

        if use_llm and api_key:
            llm_extras = extract_llm_sections(
                pp,
                ipo_id=rec.ipo_id,
                cache_dir=cache_dir,
                api_key=api_key,
                model=llm_model,
            )
            extras.update(llm_extras)

        filled, conflicts = merge_into_record(rec, extracted, doc_type=doc_type, extras=extras)
        log.info(
            "enriched %s -> filled=%d, conflicts=%d, fields=%s, extras=%s",
            rec.company_name,
            filled,
            conflicts,
            sorted(extracted.keys()),
            sorted(extras.keys()),
        )
        total_filled += filled
        total_conflicts += conflicts

        # One successfully parsed PDF per IPO is enough (RHP / Final / DRHP).
        break

    if first_pdf is None:
        return EnrichResult(ipo_id=rec.ipo_id, status="pdf_unavailable")

    return EnrichResult(
        ipo_id=rec.ipo_id,
        pdf_used=first_pdf,
        doc_type=first_type,
        pages=total_pages,
        filled=total_filled,
        conflicts=total_conflicts,
        status="enriched" if total_filled > 0 else "unchanged",
    )
