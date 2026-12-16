"""Backfill BSE RHP/Prospectus PDFs (from GetMkt_ISSUE_BBS_IPO) and extract financials/extras."""
from __future__ import annotations

import argparse
import glob
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

from .config import load_settings
from .models import Document, Provenanced
from .pdf_enrich import enrich_record
from .pdf_enrich.merge import _derive_financial_extras
from .run import _client
from .storage import RecordStore, dump_json, load_records_from_json
from .validator import validate_record

_BSE_DETAIL_API = "https://api.bseindia.com/BseIndiaAPI/api/GetMkt_ISSUE_BBS_IPO/w"
_BSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bseindia.com/",
    "Origin": "https://www.bseindia.com",
}


def _build_ipono_lookup(raw_dir: Path, year: int) -> tuple[dict[str, str], dict[str, str]]:
    by_name: dict[str, str] = {}
    by_scrip: dict[str, str] = {}
    for rf in glob.glob(str(raw_dir / "bse" / str(year) / "*.json")):
        try:
            rd = json.loads(Path(rf).read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(rd, dict) or not rd.get("IPO_NO"):
            continue
        ino = str(rd["IPO_NO"])
        nm = re.sub(r"[^A-Z0-9]", "", (rd.get("Scrip_Name") or rd.get("CompanyName") or "").upper())
        if nm:
            by_name[nm] = ino
        sc = str(rd.get("Scrip_cd") or "").strip()
        if sc:
            by_scrip[sc] = ino
    return by_name, by_scrip


def _find_ipo_no(rec, by_name: dict[str, str], by_scrip: dict[str, str]) -> str | None:
    urls = [rec.detail_url or ""] + [r.source_url or "" for r in (rec.source_references or [])]
    for u in urls:
        m = re.search(r"IPONo=(\d+)", u, re.I)
        if m:
            return m.group(1)
    if rec.exchange_symbol and rec.exchange_symbol in by_scrip:
        return by_scrip[rec.exchange_symbol]
    nm = re.sub(r"[^A-Z0-9]", "", rec.company_name.upper())
    return by_name.get(nm)


def backfill_bse_rhp(year: int = 2025) -> None:
    settings = load_settings()
    by_name, by_scrip = _build_ipono_lookup(settings.raw_data_dir, year)
    records = load_records_from_json(settings.json_out_dir, year=year)
    targets = [r for r in records if not (r.financials and r.financials.value)]

    print(f"[{year}] Total records: {len(records)} | Missing financials: {len(targets)}", flush=True)
    if not targets:
        return

    store = RecordStore(settings.database_url)
    now = datetime.now(timezone.utc).isoformat()
    pdfs_added = 0
    financials_filled = 0

    try:
        with _client(settings) as http:
            for idx, rec in enumerate(targets, 1):
                ipo_no = _find_ipo_no(rec, by_name, by_scrip)
                added_here = False
                if ipo_no:
                    try:
                        resp = http.get(_BSE_DETAIL_API, params={"IPO_NO": ipo_no}, headers=_BSE_HEADERS)
                        if resp.status_code == 200 and resp.text:
                            data = resp.json()
                            docs = list((rec.documents.value if rec.documents else None) or [])
                            seen_urls = {d.url for d in docs}
                            for v in data.values():
                                for row in (v if isinstance(v, list) else []):
                                    if not isinstance(row, dict):
                                        continue
                                    for rk, rv in row.items():
                                        if isinstance(rv, str) and (".pdf" in rv.lower() or ".zip" in rv.lower()):
                                            if any(t in rk.lower() or t in rv.lower() for t in ("prospectus", "rhp", "drhp")):
                                                full = urljoin("https://www.bseindia.com/", rv.strip())
                                                if full not in seen_urls:
                                                    docs.insert(0, Document(doc_type="RHP", url=full))
                                                    seen_urls.add(full)
                                                    added_here = True
                                    if rec.lot_size.value is None and row.get("Market_Lot"):
                                        try:
                                            lot = int(str(row["Market_Lot"]).replace(",", "").strip())
                                            if lot > 0:
                                                rec.lot_size = Provenanced(value=lot, source="bse", confidence=0.9)
                                        except ValueError:
                                            pass
                            if added_here:
                                rec.documents = Provenanced(value=docs, source="bse", confidence=0.9)
                                pdfs_added += 1
                    except Exception as exc:
                        print(f"  [API ERR] {rec.company_name} (IPO_NO={ipo_no}): {exc}", flush=True)

                if rec.documents and rec.documents.value:
                    enrich_record(rec, cache_dir=settings.cache_dir, http=http, use_llm=False, allow_ocr=False)
                    if rec.financials and rec.financials.value:
                        _derive_financial_extras(rec)
                        financials_filled += 1

                validate_record(rec)
                dump_json(rec, settings.json_out_dir)
                store.upsert(rec, now_iso=now)
                fin_ok = bool(rec.financials and rec.financials.value)
                print(
                    f"[{idx}/{len(targets)}] {rec.company_name} | rhp_added={added_here} | financials={fin_ok}",
                    flush=True,
                )
    finally:
        store.close()

    print(
        f"DONE [{year}]: pdfs_added={pdfs_added}, financials_filled={financials_filled}/{len(targets)}",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill BSE RHP PDFs and extract financials.")
    parser.add_argument("--year", type=int, default=2025)
    args = parser.parse_args()
    backfill_bse_rhp(args.year)


if __name__ == "__main__":
    main()
