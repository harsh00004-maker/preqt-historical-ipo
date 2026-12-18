"""Year-wise CLI orchestrator for the Preqt Historical IPO Restoration pipeline."""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path

from .config import load_settings, require_credentials
from .dedup import compare_records, find_duplicates, normalize_company_key
from .http import RateLimitedClient
from .normalize import (
    build_step1_payload_from_record,
    build_step2_payload_from_record,
    build_step3_payload_from_record,
    build_step4_payload_from_record,
    build_step5_payload_from_record,
)
from .pdf_enrich import enrich_record
from .preqt_client import (
    PreqtApiError,
    create_merchant_banker,
    extract_deal_id,
    find_merchant_banker_name,
    login,
    post_step,
)
from .sources import collect_year
from .state import StateStore
from .storage import RecordStore, _merge_records, dump_json, load_records_from_json
from .validator import validate_record

log = logging.getLogger("preqt_historical")


def _configure_logging(level: str, log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "run.log"
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s :: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stderr),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _client(settings) -> RateLimitedClient:
    return RateLimitedClient(
        user_agent=settings.user_agent,
        timeout=settings.request_timeout,
        min_interval=settings.request_min_interval,
    )


def process_year(
    store: RecordStore,
    http: RateLimitedClient,
    settings,
    year: int,
    *,
    sources: list[str] | None = None,
) -> str:
    """Run Discovery -> Validate -> Dedup -> Store for one year."""
    now = _now_iso()
    records, raw_count = collect_year(
        http,
        year,
        raw_dir=settings.raw_data_dir,
        now_iso=now,
        sources=sources,
    )

    existing_records = store.get_records_by_year(year)
    prev_drhp_records = [
        r
        for r in store.get_records_by_year(year - 1)
        if not any(d.doc_type == "RHP" for d in ((r.documents.value if r.documents else None) or []))
    ]
    success = failed = missing_brlm = 0
    total = len(records)
    for idx, rec in enumerate(records, start=1):
        log.info("[%d/%d] processing %s (%d)", idx, total, rec.company_name, year)
        try:
            for existing in existing_records:
                if existing.ipo_id != rec.ipo_id and compare_records(rec, existing) is not None:
                    rec.ipo_id = existing.ipo_id
                    break
            rec_key = normalize_company_key(rec.company_name)
            for prev_drhp in list(prev_drhp_records):
                prev_key = normalize_company_key(prev_drhp.company_name)
                same_isin = bool(rec.isin and prev_drhp.isin and rec.isin.upper() == prev_drhp.isin.upper())
                same_name = bool(
                    rec_key
                    and prev_key
                    and (
                        rec_key == prev_key
                        or (len(rec_key) >= 5 and SequenceMatcher(None, rec_key, prev_key).ratio() >= 0.90)
                    )
                )
                if same_isin or same_name:
                    merged = _merge_records(prev_drhp, rec)
                    rec.__dict__.update(merged.__dict__)
                    rec.issue_year = year
                    store.delete_record(prev_drhp.ipo_id)
                    stale_json = settings.json_out_dir / str(year - 1) / f"{prev_drhp.ipo_id}.json"
                    if stale_json.exists():
                        stale_json.unlink()
                    prev_drhp_records.remove(prev_drhp)
                    log.info(
                        "merged %d DRHP (%s) into %d RHP (%s)",
                        year - 1,
                        prev_drhp.ipo_id,
                        year,
                        rec.ipo_id,
                    )
                    break
            has_brlm = bool(rec.merchant_banker_assignments) or bool(
                rec.lead_managers and rec.lead_managers.value
            )
            if not has_brlm:
                log.info("skipping %s (%d): no merchant banker found", rec.company_name, year)
                missing_brlm += 1
                continue
            if rec.documents and rec.documents.value:
                rhp_docs = [d for d in rec.documents.value if d.doc_type == "RHP"]
                rec.documents.value = (rhp_docs[:1] or rec.documents.value[:1]) or None
            if not (rec.documents and rec.documents.value):
                log.info("[%d/%d] skipping %s (%d): no PDF found", idx, total, rec.company_name, year)
                continue
            pdf_count = len((rec.documents.value if rec.documents else None) or [])
            pdf_status = "skipped"
            pdf_filled = 0
            if rec.documents and rec.documents.value and (
                not rec.financials.value
                or not rec.extras.get("revenue_in_cr")
                or not rec.extras.get("sale_type")
                or rec.issue_size_total.value is None
                or rec.industry.value is None
                or not rec.extras.get("pe_ratio")
            ):
                try:
                    enrich_res = enrich_record(
                        rec,
                        cache_dir=settings.cache_dir,
                        http=http,
                        use_llm=False,
                        max_ocr_pages=10,
                    )
                    pdf_status = enrich_res.status
                    pdf_filled = enrich_res.filled
                except Exception:  # noqa: BLE001
                    pdf_status = "error"
                    log.warning("pdf enrich failed for %s (%d)", rec.company_name, year)
            v_status = validate_record(rec)
            if v_status == "failed":
                failed += 1
            else:
                success += 1
            store.upsert(rec, now_iso=now)
            dump_json(rec, settings.json_out_dir)
            log.info(
                "[%d/%d] saved %s (%s | pdfs=%d | pdf_status=%s | filled=%d)",
                idx,
                total,
                rec.company_name,
                v_status,
                pdf_count,
                pdf_status,
                pdf_filled,
            )
        except Exception:  # noqa: BLE001
            log.exception("failed processing %s (%d)", rec.company_name, year)
            failed += 1

    year_records = store.get_records_by_year(year)
    dup_matches = find_duplicates(year_records)
    for m in dup_matches:
        store.record_duplicate_candidate(m.ipo_id_a, m.ipo_id_b, m.score, m.reasons, now)

    if failed > 0 and success == 0:
        year_status = "FAILED"
        val_summary = "FAILED"
        notes = f"{failed} record(s) failed"
    elif raw_count == 0 and len(records) == 0:
        year_status = "COMPLETE"
        val_summary = "COMPLETE"
        notes = "No records discovered from enabled sources"
    else:
        year_status = "COMPLETE"
        val_summary = "COMPLETE"
        notes = f"failed={failed}" if failed > 0 else None

    store.upsert_year_run(
        year,
        discovered_count=raw_count,
        processed_count=len(records),
        success_count=success,
        failed_count=failed,
        duplicate_count=len(dup_matches),
        missing_count=missing_brlm,
        validation_status=val_summary,
        status=year_status,
        last_run=now,
        notes=notes,
    )
    log.info(
        "year %d -> %s (discovered=%d, processed=%d, ok=%d, failed=%d, dups=%d)",
        year,
        year_status,
        raw_count,
        len(records),
        success,
        failed,
        len(dup_matches),
    )
    return year_status


def cmd_run(settings, args) -> int:
    if args.year is not None:
        years = [args.year]
    else:
        years = list(range(args.start_year, args.end_year + 1))

    store = RecordStore(settings.database_url)
    rc = 0
    try:
        with _client(settings) as http:
            for yr in years:
                if args.resume:
                    prev = store.get_year_run(yr)
                    if prev and prev.status == "COMPLETE":
                        log.info("skipping year %d (already COMPLETE; --resume)", yr)
                        continue
                src_list = args.sources or ["sebi", "bse", "chittorgarh"]
                total_disc = total_proc = total_fail = 0
                any_ok = False
                for src in src_list:
                    log.info("starting stage %s for year %d", src, yr)
                    status = process_year(
                        store,
                        http,
                        settings,
                        yr,
                        sources=[src],
                    )
                    yr_run = store.get_year_run(yr)
                    if yr_run:
                        total_disc += yr_run.discovered_count
                        total_proc += yr_run.processed_count
                        total_fail += yr_run.failed_count
                    if status != "FAILED":
                        any_ok = True
                if len(src_list) > 1:
                    yr_records = store.get_records_by_year(yr)
                    saved_total = len(yr_records)
                    mainboard_cnt = sum(1 for r in yr_records if r.board_type == "mainboard")
                    sme_cnt = sum(1 for r in yr_records if r.board_type == "sme")
                    pdf_cnt = sum(1 for r in yr_records if r.documents and r.documents.value)
                    dup_total = len(find_duplicates(yr_records))
                    final_status = "COMPLETE" if any_ok else "FAILED"
                    store.upsert_year_run(
                        yr,
                        discovered_count=total_disc,
                        processed_count=total_proc,
                        success_count=saved_total,
                        failed_count=total_fail,
                        duplicate_count=dup_total,
                        missing_count=0,
                        validation_status=final_status,
                        status=final_status,
                        last_run=_now_iso(),
                        notes=f"sources={','.join(src_list)}",
                    )
                    log.info(
                        "year %d ALL STAGES COMPLETE -> total=%d (mainboard=%d, sme=%d, with_pdf=%d, failed=%d, dups=%d)",
                        yr,
                        saved_total,
                        mainboard_cnt,
                        sme_cnt,
                        pdf_cnt,
                        total_fail,
                        dup_total,
                    )
                if not any_ok:
                    rc = 1
    finally:
        store.close()
    return rc


def cmd_status(settings, _args) -> int:
    store = RecordStore(settings.database_url)
    try:
        runs = store.list_year_runs()
        if not runs:
            print("No historical year runs recorded yet.")
            return 0
        print(f"{'YEAR':<6} {'DISC':>6} {'PROC':>6} {'OK':>6} {'FAIL':>6} {'DUPS':>6} {'STATUS':<10} {'LAST_RUN'}")
        for r in runs:
            print(
                f"{r.year:<6} {r.discovered_count:>6} {r.processed_count:>6} "
                f"{r.success_count:>6} {r.failed_count:>6} {r.duplicate_count:>6} "
                f"{r.status:<10} {r.last_run or '-'}"
            )
    finally:
        store.close()
    return 0


def cmd_query_banker(settings, args) -> int:
    store = RecordStore(settings.database_url)
    try:
        rows = store.query_by_merchant_banker(args.name)
        if not rows:
            print(f"No IPOs found for Merchant Banker matching {args.name!r}")
            return 0
        for r in rows:
            print(
                f"{r['issue_year'] or '????'} | {r['company_name']} ({r['board_type']}) | "
                f"BRLM: {r['normalized_name']} [raw={r['raw_name']!r}, {r['review_status']}] | "
                f"Source: {r['source']} ({r['source_url'] or '-'})"
            )
        print(f"\nTotal: {len(rows)} mapping(s)")
    finally:
        store.close()
    return 0


def cmd_enrich(settings, args) -> int:
    records = load_records_from_json(settings.json_out_dir, year=args.year)
    if args.limit:
        records = records[: args.limit]
    if not records:
        print("No JSON records found to enrich.")
        return 0

    store: RecordStore | None = None
    if not args.no_db:
        db_url = args.db or settings.database_url
        try:
            store = RecordStore(db_url)
        except Exception as exc:  # noqa: BLE001
            log.warning("DB unavailable (%s); continuing with JSON-only enrichment", exc)

    now = _now_iso()
    enriched_count = unchanged_count = no_pdf_count = total_fields_filled = 0
    http = _client(settings) if args.download else None
    total = len(records)
    try:
        for idx, rec in enumerate(records, start=1):
            res = enrich_record(
                rec,
                cache_dir=settings.cache_dir,
                http=http,
                use_llm=args.llm,
                api_key=settings.anthropic_api_key,
                llm_model=settings.llm_model,
                max_pages=args.max_pages,
                allow_ocr=not args.no_ocr,
                max_ocr_pages=args.max_ocr_pages,
            )
            print(f"[{idx}/{total}] {rec.company_name}: {res.status} (filled={res.filled})", flush=True)
            if res.status == "enriched":
                enriched_count += 1
                total_fields_filled += res.filled
                validate_record(rec)
                dump_json(rec, settings.json_out_dir)
                if store is not None:
                    store.upsert(rec, now_iso=now)
            elif res.status == "unchanged":
                unchanged_count += 1
                if store is not None:
                    store.upsert(rec, now_iso=now)
            else:
                no_pdf_count += 1
    finally:
        if http is not None:
            http.close()
        if store is not None:
            store.close()

    print(
        f"Enrich complete: total={len(records)}, enriched={enriched_count}, "
        f"unchanged={unchanged_count}, no_pdf={no_pdf_count}, fields_filled={total_fields_filled}"
    )
    return 0


def _post_one_record(
    rec,
    http: RateLimitedClient,
    base_url: str,
    token: str,
    state: StateStore,
    *,
    all_steps: bool,
    force: bool,
) -> str:
    existing = state.get_deal(rec.slug)
    if existing and not force:
        deal_id, last_step = existing
        if not all_steps or last_step >= 5:
            return "skipped"
    else:
        deal_id, last_step = None, 0

    if not deal_id or force:
        p1 = build_step1_payload_from_record(rec)
        try:
            resp = post_step(http, base_url, token, 1, p1)
        except PreqtApiError as exc:
            sebi_reg = (rec.extras or {}).get("merchant_banker_sebi_reg")
            lms = (rec.lead_managers.value if rec.lead_managers else None) or []
            if exc.status_code in (400, 404, 422) and "merchant" in exc.body.lower() and lms:
                matched_name = None
                if sebi_reg:
                    try:
                        create_merchant_banker(
                            http,
                            base_url,
                            token,
                            name=lms[0],
                            sebi_registration_no=sebi_reg,
                            website=(rec.extras or {}).get("merchant_banker_website"),
                            category=(rec.extras or {}).get("merchant_banker_category"),
                            headquarters=(rec.extras or {}).get("merchant_banker_headquarters"),
                        )
                        matched_name = lms[0]
                    except PreqtApiError as mb_exc:
                        if mb_exc.status_code == 409:
                            matched_name = find_merchant_banker_name(
                                http,
                                base_url,
                                token,
                                sebi_registration_no=sebi_reg,
                                candidate_names=lms,
                            )
                        else:
                            raise
                else:
                    matched_name = find_merchant_banker_name(
                        http,
                        base_url,
                        token,
                        candidate_names=lms,
                    )
                if not matched_name:
                    raise
                p1["merchant_banker"]["data"]["banker_name"] = matched_name
                resp = post_step(http, base_url, token, 1, p1)
            else:
                raise
        deal_id = extract_deal_id(resp)
        if not deal_id:
            raise RuntimeError(f"Step 1 did not return deal_id for {rec.slug}")
        state.upsert(rec.slug, deal_id, 1)
        last_step = 1

    if all_steps:
        builders = {
            2: build_step2_payload_from_record,
            3: build_step3_payload_from_record,
            4: build_step4_payload_from_record,
            5: build_step5_payload_from_record,
        }
        for step_no, builder in builders.items():
            if last_step >= step_no and not force:
                continue
            payload = builder(rec, deal_id)
            post_step(http, base_url, token, step_no, payload)
            state.upsert(rec.slug, deal_id, step_no)

    return "posted"


def cmd_post(settings, args) -> int:
    records = load_records_from_json(settings.json_out_dir, year=args.year)
    if args.limit:
        records = records[: args.limit]
    if not records:
        print(f"No JSON records found for year {args.year}.")
        return 0

    if args.dry_run:
        built = 0
        for rec in records:
            build_step1_payload_from_record(rec)
            if args.all_steps:
                build_step2_payload_from_record(rec, "dry-run-id")
                build_step3_payload_from_record(rec, "dry-run-id")
                build_step4_payload_from_record(rec, "dry-run-id")
                build_step5_payload_from_record(rec, "dry-run-id")
            built += 1
        print(
            f"Dry-run OK: built {'Steps 1-5' if args.all_steps else 'Step 1'} payloads "
            f"for {built} record(s) from year {args.year} -> target {settings.preqt_base_url}"
        )
        return 0

    require_credentials(settings)
    state = StateStore(settings.state_db_path)
    posted = skipped = failed = 0
    try:
        with _client(settings) as http:
            token = login(http, settings.preqt_base_url, settings.preqt_email, settings.preqt_password)
            for rec in records:
                try:
                    outcome = _post_one_record(
                        rec,
                        http,
                        settings.preqt_base_url,
                        token,
                        state,
                        all_steps=args.all_steps,
                        force=args.force,
                    )
                    if outcome == "skipped":
                        skipped += 1
                    else:
                        posted += 1
                except PreqtApiError as exc:
                    log.error("failed posting %s: %s | body=%s", rec.slug, exc, exc.body[:300])
                    failed += 1
                except Exception as exc:  # noqa: BLE001
                    log.error("failed posting %s: %s", rec.slug, exc)
                    failed += 1
    finally:
        state.close()

    print(f"Post complete (year={args.year}): posted={posted}, skipped={skipped}, failed={failed}")
    return 1 if failed > 0 and posted == 0 else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="preqt-historical", description=__doc__)
    p.add_argument("--log-level", default=None, help="Override LOG_LEVEL")
    sub = p.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Discover, validate, deduplicate, and store historical IPOs")
    grp = p_run.add_mutually_exclusive_group(required=True)
    grp.add_argument("--year", type=int, help="Single historical year (e.g. 2005)")
    grp.add_argument("--start-year", type=int, help="Start year for range")
    p_run.add_argument("--end-year", type=int, default=datetime.now().year, help="End year for range")
    p_run.add_argument("--resume", action="store_true", help="Skip years already marked COMPLETE")
    p_run.add_argument("--sources", nargs="+", choices=["sebi", "bse", "chittorgarh"], default=["sebi", "bse", "chittorgarh"])
    p_run.set_defaults(func=cmd_run)

    p_stat = sub.add_parser("status", help="Show per-year processing status")
    p_stat.set_defaults(func=cmd_status)

    p_qb = sub.add_parser("query-banker", help="List IPOs managed by a Merchant Banker across years")
    p_qb.add_argument("--name", required=True, help="Merchant Banker name or partial match")
    p_qb.set_defaults(func=cmd_query_banker)

    p_en = sub.add_parser("enrich", help="Enrich JSON/DB records from any available PDF (RHP/DRHP/SEBI/BSE)")
    p_en.add_argument("--year", type=int, default=None, help="Year to enrich (e.g. 2006)")
    p_en.add_argument("--limit", type=int, default=None, help="Max records to process")
    p_en.add_argument("--download", action="store_true", help="Download PDFs not already in cache")
    p_en.add_argument("--llm", action="store_true", help="Run optional Claude API prose extraction")
    p_en.add_argument("--max-pages", type=int, default=None, help="Cap pages parsed per PDF")
    p_en.add_argument("--no-ocr", action="store_true", help="Disable tesseract OCR fallback for scanned PDFs")
    p_en.add_argument("--max-ocr-pages", type=int, default=25, help="Max scanned pages to OCR per PDF (default: 25)")
    p_en.add_argument("--db", default=None, help="Override DATABASE_URL (e.g. sqlite:///data/records.sqlite)")
    p_en.add_argument("--no-db", action="store_true", help="Skip DB upsert and only update JSON files")
    p_en.set_defaults(func=cmd_enrich)

    p_post = sub.add_parser("post", help="Push enriched IPO records to Preqt staging via state.sqlite")
    p_post.add_argument("--year", type=int, required=True, help="Year to push (e.g. 2006)")
    p_post.add_argument("--all-steps", action="store_true", help="Push Steps 1-5 (default: Step 1 only)")
    p_post.add_argument("--limit", type=int, default=None, help="Max records to push")
    p_post.add_argument("--force", action="store_true", help="Re-push even if slug exists in state.sqlite")
    p_post.add_argument("--dry-run", action="store_true", help="Build payloads without calling staging API")
    p_post.set_defaults(func=cmd_post)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()
    _configure_logging(args.log_level or settings.log_level, settings.log_dir)
    return args.func(settings, args)


if __name__ == "__main__":
    sys.exit(main())
