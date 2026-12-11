"""Year-wise CLI orchestrator for the Preqt Historical IPO Restoration pipeline."""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

from .config import load_settings
from .dedup import find_duplicates
from .http import RateLimitedClient
from .sources import collect_year
from .storage import RecordStore, dump_json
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

    success = failed = missing_brlm = 0
    for rec in records:
        try:
            v_status = validate_record(rec)
            if v_status == "failed":
                failed += 1
            else:
                success += 1
            if not rec.merchant_banker_assignments and not (rec.lead_managers and rec.lead_managers.value):
                missing_brlm += 1
            store.upsert(rec, now_iso=now)
            dump_json(rec, settings.json_out_dir)
        except Exception:  # noqa: BLE001
            log.exception("failed processing %s (%d)", rec.company_name, year)
            failed += 1

    year_records = store.get_records_by_year(year)
    dup_matches = find_duplicates(year_records)
    for m in dup_matches:
        store.record_duplicate_candidate(m.ipo_id_a, m.ipo_id_b, m.score, m.reasons, now)

    if raw_count == 0 and len(records) == 0:
        year_status = "PARTIAL"
        val_summary = "UNVERIFIED"
        notes = "No records discovered from enabled sources"
    elif failed > 0 and success == 0:
        year_status = "FAILED"
        val_summary = "FAILED"
        notes = f"{failed} record(s) failed"
    elif failed > 0 or missing_brlm > 0:
        year_status = "PARTIAL"
        val_summary = "PARTIALLY_VERIFIED"
        notes = f"failed={failed}, missing_brlm={missing_brlm}"
    else:
        year_status = "COMPLETE"
        val_summary = "VERIFIED"
        notes = None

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
                status = process_year(
                    store,
                    http,
                    settings,
                    yr,
                    sources=args.sources,
                )
                if status == "FAILED":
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
    p_run.add_argument("--sources", nargs="+", choices=["nse", "sebi", "bse", "aibi"], default=None)
    p_run.set_defaults(func=cmd_run)

    p_stat = sub.add_parser("status", help="Show per-year processing status")
    p_stat.set_defaults(func=cmd_status)

    p_qb = sub.add_parser("query-banker", help="List IPOs managed by a Merchant Banker across years")
    p_qb.add_argument("--name", required=True, help="Merchant Banker name or partial match")
    p_qb.set_defaults(func=cmd_query_banker)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()
    _configure_logging(args.log_level or settings.log_level, settings.log_dir)
    return args.func(settings, args)


if __name__ == "__main__":
    sys.exit(main())
