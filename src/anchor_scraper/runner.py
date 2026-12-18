"""Standalone runner for the 2024 Anchor Investor Scraper (first 50 IPOs)."""
from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .detector import AnchorDocumentAnalysis, analyze_anchor_document
from .discovery import discover_anchor_documents
from .downloader import download_anchor_pdf
from .extractor import TableExtractionResult, extract_anchor_table
from .models import (
    AnchorDocumentCandidate,
    AnchorExtractionRecord,
    AnchorIpoSummary,
)
from .storage import AnchorStore, dump_anchor_json
from .utils import BSE_HEADERS, BSE_HOME, RateLimitedClient, load_ipos_from_preqt_db
from .validator import validate_anchor_extraction

log = logging.getLogger("anchor_scraper")

_DEFAULT_PREQT_DB = Path("data/records.sqlite")


@dataclass
class AnchorRunStats:
    total_year_ipos: int = 0
    selected_ipos: int = 0
    bse_docs_found: int = 0
    anchor_docs_found: int = 0
    successfully_extracted: int = 0
    review_required: int = 0
    no_anchor_data: int = 0
    investor_records_extracted: int = 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_anchor_scraper(
    *,
    year: int = 2024,
    limit: int = 50,
    preqt_db_path: Path = _DEFAULT_PREQT_DB,
    anchor_db_url: str = "data/anchor_records.sqlite",
    anchor_json_dir: Path = Path("data/anchor_json"),
    cache_dir: Path = Path("data/cache"),
) -> AnchorRunStats:
    """Discover, download, extract, validate, and store Anchor Investor data."""
    anchor_store = AnchorStore(anchor_db_url)
    stats = AnchorRunStats()

    try:
        all_year_records = load_ipos_from_preqt_db(preqt_db_path, year)
        stats.total_year_ipos = len(all_year_records)
        selected = all_year_records[:limit]
        stats.selected_ipos = len(selected)

        header = (
            f"{year} Anchor Investor Scraper\n"
            f"Total {year} IPOs: {stats.total_year_ipos}\n"
            f"Processing first {stats.selected_ipos} IPOs"
        )
        print(header)
        log.info(header.replace("\n", " | "))
        for idx, rec in enumerate(selected, start=1):
            log.info("  Selected [%d/%d] %s (%s)", idx, stats.selected_ipos, rec.company_name, rec.ipo_id)

        with RateLimitedClient(timeout=30, min_interval=0.8) as http:
            http.warm_session(BSE_HOME, headers={"User-Agent": BSE_HEADERS["User-Agent"]})

            for idx, rec in enumerate(selected, start=1):
                candidates = discover_anchor_documents(http, rec, warmed=True)
                bse_docs = [c for c in candidates if c.priority <= 3]
                has_bse_doc = bool(bse_docs)
                if has_bse_doc:
                    stats.bse_docs_found += 1

                chosen_cand: Optional[AnchorDocumentCandidate] = None
                chosen_pdf: Optional[Path] = None
                chosen_analysis: Optional[AnchorDocumentAnalysis] = None
                chosen_extraction = TableExtractionResult()

                for cand in candidates:
                    pdf_path = download_anchor_pdf(http, cand, cache_dir, year)
                    if not pdf_path:
                        continue
                    max_p = 10 if cand.priority == 4 else 40
                    analysis = analyze_anchor_document(
                        pdf_path,
                        fallback_doc_date=cand.document_date,
                        max_pages=max_p,
                    )
                    if analysis.is_final_allocation_doc:
                        chosen_cand = cand
                        chosen_pdf = pdf_path
                        chosen_analysis = analysis
                        chosen_extraction = extract_anchor_table(
                            pdf_path, cand, analysis, max_pages=max_p
                        )
                        break

                anchor_doc_found = chosen_analysis is not None and chosen_analysis.is_final_allocation_doc
                if anchor_doc_found:
                    stats.anchor_docs_found += 1

                total_shares = (
                    chosen_extraction.table_total_shares
                    or (chosen_analysis.total_anchor_shares if chosen_analysis else None)
                )
                total_amount = chosen_extraction.table_total_amount
                alloc_price = chosen_analysis.anchor_allocation_price if chosen_analysis else None
                if total_amount is None and total_shares and alloc_price:
                    total_amount = round(total_shares * alloc_price, 2)

                summary = AnchorIpoSummary(
                    ipo_id=rec.ipo_id,
                    company_name=rec.company_name,
                    issue_year=rec.issue_year or year,
                    isin=rec.isin,
                    exchange_symbol=rec.exchange_symbol,
                    total_anchor_shares=total_shares,
                    total_anchor_amount=total_amount,
                    anchor_allocation_price=alloc_price,
                    reported_investor_count=(
                        chosen_analysis.reported_investor_count if chosen_analysis else None
                    ),
                    extracted_investor_count=len(chosen_extraction.investors),
                    anchor_bidding_date=(
                        chosen_analysis.anchor_bidding_date if chosen_analysis else None
                    ),
                    document_date=(
                        chosen_analysis.document_date
                        if chosen_analysis
                        else (chosen_cand.document_date if chosen_cand else None)
                    ),
                    source=chosen_cand.source if chosen_cand else "bse",
                    source_url=chosen_cand.url if chosen_cand else None,
                    source_priority=chosen_cand.priority if chosen_cand else None,
                    document_title=chosen_cand.title if chosen_cand else None,
                    local_pdf_path=str(chosen_pdf) if chosen_pdf else None,
                )

                if chosen_analysis is None:
                    val_status = "no_anchor_data"
                    val_reasons = ["No final BSE Anchor Investor allocation document found"]
                else:
                    val_res = validate_anchor_extraction(summary, chosen_analysis, chosen_extraction)
                    val_status = val_res.status
                    val_reasons = val_res.reasons

                if val_status == "pass":
                    stats.successfully_extracted += 1
                    stats.investor_records_extracted += len(chosen_extraction.investors)
                    val_label = "PASS"
                elif val_status == "review_required":
                    stats.review_required += 1
                    val_label = "REVIEW"
                    log.warning(
                        "REVIEW REQUIRED for %s (%s): %s",
                        rec.company_name,
                        rec.ipo_id,
                        "; ".join(val_reasons),
                    )
                else:
                    stats.no_anchor_data += 1
                    val_label = "NO_DATA"

                out_record = AnchorExtractionRecord(
                    summary=summary,
                    investors=chosen_extraction.investors,
                    validation_status=val_status,
                    validation_reasons=val_reasons,
                    discovered_documents=candidates,
                    updated_at=_now_iso(),
                )
                dump_anchor_json(out_record, anchor_json_dir)
                anchor_store.save(out_record)

                block = (
                    f"[{idx}/{stats.selected_ipos}] {rec.company_name}\n"
                    f"BSE document: {'found' if has_bse_doc else 'not found'}\n"
                    f"Anchor document: {'found' if anchor_doc_found else 'not found'}\n"
                    f"Investors extracted: {len(chosen_extraction.investors)}\n"
                    f"Validation: {val_label}"
                )
                print(block)
                log.info(block.replace("\n", " | "))
    finally:
        anchor_store.close()

    summary_text = (
        "\nAnchor Investor Scraper Summary\n"
        "--------------------------------\n"
        f"{year} IPOs selected: {stats.selected_ipos}\n"
        f"BSE documents found: {stats.bse_docs_found}\n"
        f"Anchor documents found: {stats.anchor_docs_found}\n"
        f"Successfully extracted: {stats.successfully_extracted}\n"
        f"Review required: {stats.review_required}\n"
        f"No anchor data found: {stats.no_anchor_data}\n"
        f"Investor records extracted: {stats.investor_records_extracted}"
    )
    print(summary_text)
    log.info(summary_text.replace("\n", " | "))
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="anchor-scraper",
        description="Standalone BSE-first Anchor Investor Scraper for Preqt Historical IPOs",
    )
    parser.add_argument("--year", type=int, default=2024, help="Issue year (default: 2024)")
    parser.add_argument("--limit", type=int, default=50, help="Number of IPOs to process (default: 50)")
    parser.add_argument("--preqt-db", default=str(_DEFAULT_PREQT_DB), help="Path to Preqt records.sqlite")
    parser.add_argument("--anchor-db", default="data/anchor_records.sqlite", help="Output SQLite/DB URL")
    parser.add_argument("--out-dir", default="data/anchor_json", help="Output anchor JSON directory")
    parser.add_argument("--cache-dir", default="data/cache", help="PDF cache directory")
    parser.add_argument("--log-level", default="INFO", help="Log level")
    args = parser.parse_args(argv)

    log_dir = Path("data/logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stderr),
            logging.FileHandler(log_dir / "anchor_scraper.log", encoding="utf-8"),
        ],
    )
    run_anchor_scraper(
        year=args.year,
        limit=args.limit,
        preqt_db_path=Path(args.preqt_db),
        anchor_db_url=args.anchor_db,
        anchor_json_dir=Path(args.out_dir),
        cache_dir=Path(args.cache_dir),
    )
    return 0
