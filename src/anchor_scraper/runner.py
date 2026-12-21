"""Standalone runner for the 2024 Anchor Investor Scraper (first 50 IPOs)."""
from __future__ import annotations

import argparse
import json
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
from .leaderboard import export_leaderboard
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
    offset: int = 0,
    name: Optional[str] = None,
    preqt_db_path: Path = _DEFAULT_PREQT_DB,
    anchor_db_url: str = "data/anchor_records.sqlite",
    anchor_json_dir: Path = Path("data/anchor_json"),
    cache_dir: Path = Path("data/cache"),
    cached_only: bool = False,
) -> AnchorRunStats:
    """Discover, download, extract, validate, and store Anchor Investor data."""
    anchor_store = AnchorStore(anchor_db_url)
    stats = AnchorRunStats()

    try:
        all_year_records = load_ipos_from_preqt_db(preqt_db_path, year)
        stats.total_year_ipos = len(all_year_records)
        filtered = (
            [
                r
                for r in all_year_records
                if name.lower() in r.company_name.lower() or name.lower() == r.ipo_id.lower()
            ]
            if name
            else all_year_records
        )
        selected = filtered[offset : offset + limit]
        stats.selected_ipos = len(selected)

        if name:
            range_desc = f"Processing {stats.selected_ipos} IPO(s) matching {name!r}"
        elif offset > 0:
            range_desc = f"Processing {stats.selected_ipos} IPOs (offset {offset})"
        else:
            range_desc = f"Processing first {stats.selected_ipos} IPOs"
        header = (
            f"{year} Anchor Investor Scraper\n"
            f"Total {year} IPOs: {stats.total_year_ipos}\n"
            f"{range_desc}"
        )
        print(header)
        log.info(header.replace("\n", " | "))
        for idx, rec in enumerate(selected, start=1):
            log.info("  Selected [%d/%d] %s (%s)", idx, stats.selected_ipos, rec.company_name, rec.ipo_id)

        with RateLimitedClient(timeout=30, min_interval=0.8) as http:
            if not cached_only:
                http.warm_session(BSE_HOME, headers={"User-Agent": BSE_HEADERS["User-Agent"]})

            for idx, rec in enumerate(selected, start=1):
                if cached_only:
                    cached_pdfs = sorted((cache_dir / "anchor" / str(year)).glob(f"{rec.ipo_id}_*.pdf"))
                    cand_pairs: list[tuple[AnchorDocumentCandidate, Path]] = []
                    for p in cached_pdfs:
                        meta_path = p.with_suffix(".meta.json")
                        meta = {}
                        if meta_path.exists():
                            try:
                                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                            except Exception:  # noqa: BLE001
                                meta = {}
                        cand_pairs.append(
                            (
                                AnchorDocumentCandidate(
                                    ipo_id=rec.ipo_id,
                                    company_name=rec.company_name,
                                    source=meta.get("source") or "bse_notice",
                                    url=meta.get("url") or f"cache://{p.name}",
                                    priority=int(meta.get("priority") or 1),
                                    title=meta.get("title") or p.name,
                                    notice_no=meta.get("notice_no"),
                                    document_date=meta.get("document_date")
                                    or datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d"),
                                    page_url=meta.get("page_url"),
                                ),
                                p,
                            )
                        )
                    cand_pairs.sort(key=lambda pair: (pair[0].priority, pair[1].name))
                    candidates = [pair[0] for pair in cand_pairs]
                    cached_pdfs = [pair[1] for pair in cand_pairs]
                    has_bse_doc = bool(cached_pdfs)
                else:
                    candidates = discover_anchor_documents(http, rec, warmed=True)
                    bse_docs = [c for c in candidates if c.priority <= 3]
                    has_bse_doc = bool(bse_docs)
                    cached_pdfs = []

                if has_bse_doc:
                    stats.bse_docs_found += 1

                chosen_cand: Optional[AnchorDocumentCandidate] = None
                chosen_pdf: Optional[Path] = None
                chosen_analysis: Optional[AnchorDocumentAnalysis] = None
                chosen_extraction = TableExtractionResult()

                for cand_idx, cand in enumerate(candidates):
                    pdf_path = cached_pdfs[cand_idx] if cached_only else download_anchor_pdf(http, cand, cache_dir, year)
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
                if val_status == "pass" and "://" not in str(anchor_db_url):
                    try:
                        export_leaderboard(
                            anchor_db=Path(anchor_db_url),
                            ipo_db=preqt_db_path,
                        )
                    except Exception as exc:
                        log.warning("Leaderboard auto-update failed: %s", exc)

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
    parser.add_argument("--offset", type=int, default=0, help="Number of IPOs to skip before processing (default: 0)")
    parser.add_argument("--name", default=None, help="Filter IPOs by company name substring or ipo_id")
    parser.add_argument("--preqt-db", default=str(_DEFAULT_PREQT_DB), help="Path to Preqt records.sqlite")
    parser.add_argument("--anchor-db", default="data/anchor_records.sqlite", help="Output SQLite/DB URL")
    parser.add_argument("--out-dir", default="data/anchor_json", help="Output anchor JSON directory")
    parser.add_argument("--cache-dir", default="data/cache", help="PDF cache directory")
    parser.add_argument("--cached-only", action="store_true", help="Process only already-cached PDFs without network calls")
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
        offset=args.offset,
        name=args.name,
        preqt_db_path=Path(args.preqt_db),
        anchor_db_url=args.anchor_db,
        anchor_json_dir=Path(args.out_dir),
        cache_dir=Path(args.cache_dir),
        cached_only=args.cached_only,
    )
    return 0
