"""Backfill ``listing_price`` (listing day open price) and ``isin`` from BSE Bhavcopy."""
from __future__ import annotations

import csv
import io
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import httpx

from .models import IpoRecord, IpoStatus, Provenanced
from .storage import dump_json, load_records_from_json

_BHAVCOPY_URL = (
    "https://www.bseindia.com/download/BhavCopy/Equity/"
    "BhavCopy_BSE_CM_0_0_0_{ymd}_F_0000.CSV"
)
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bseindia.com/",
    "Accept": "text/csv,text/plain,*/*",
}

_STOP_WORDS = {"LIMITED", "LTD", "PRIVATE", "PVT", "INDIA", "THE", "AND"}


def _norm_name(name: str) -> str:
    s = name.upper().replace("&", " AND ")
    s = re.sub(r"[^A-Z0-9\s]", " ", s)
    s = re.sub(r"\bLIMITED\b", "LTD", s)
    s = re.sub(r"\bPRIVATE\b", "PVT", s)
    return re.sub(r"\s+", " ", s).strip()


def _sig_tokens(name: str) -> list[str]:
    return [t for t in _norm_name(name).split() if t not in _STOP_WORDS]


def _fetch_bhavcopy(
    dt_iso: str,
    cache_dir: Path,
    client: httpx.Client,
) -> list[dict[str, str]]:
    ymd = dt_iso.replace("-", "")
    csv_path = cache_dir / f"{ymd}.csv"
    miss_path = cache_dir / f"{ymd}.miss"

    if csv_path.exists():
        text = csv_path.read_text(encoding="utf-8", errors="replace")
        return list(csv.DictReader(io.StringIO(text)))
    if miss_path.exists():
        return []

    url = _BHAVCOPY_URL.format(ymd=ymd)
    try:
        resp = client.get(url, headers=_HEADERS, timeout=20.0, follow_redirects=True)
    except httpx.HTTPError:
        return []

    if resp.status_code == 200 and resp.text.startswith("TradDt"):
        cache_dir.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(resp.text, encoding="utf-8")
        time.sleep(0.15)
        return list(csv.DictReader(io.StringIO(resp.text)))

    if resp.status_code in (404, 410):
        cache_dir.mkdir(parents=True, exist_ok=True)
        miss_path.write_text("", encoding="utf-8")
    return []


def _parse_float(val: Optional[str]) -> Optional[float]:
    if not val:
        return None
    try:
        f = float(val.strip())
        return f if f > 0 else None
    except ValueError:
        return None


def _close_matches(row: dict[str, str], expected_close: Optional[float]) -> bool:
    if expected_close is None:
        return True
    cls_p = _parse_float(row.get("ClsPric"))
    if cls_p is None:
        return True
    tol = max(1.0, 0.03 * expected_close)
    return abs(cls_p - expected_close) <= tol


def _match_row(
    rec: IpoRecord,
    rows: list[dict[str, str]],
) -> Optional[dict[str, str]]:
    if not rows:
        return None

    sym = (rec.exchange_symbol or "").strip()
    expected_close = rec.listing_day_close.value

    # 1. Exact BSE scrip code match (6-digit FinInstrmId)
    if sym.isdigit() and len(sym) >= 5:
        for row in rows:
            if (row.get("FinInstrmId") or "").strip() == sym:
                return row

    # 2. Normalized company name match (BSE truncates FinInstrmNm at 30 chars)
    comp_norm = _norm_name(rec.company_name)
    comp_nospace = comp_norm.replace(" ", "")
    comp_tokens = _sig_tokens(rec.company_name)

    candidates: list[tuple[int, dict[str, str]]] = []
    for row in rows:
        row_name = (row.get("FinInstrmNm") or "").strip()
        if not row_name:
            continue
        row_norm = _norm_name(row_name)
        row_nospace = row_norm.replace(" ", "")

        score = 0
        if row_nospace == comp_nospace:
            score = 100
        elif len(row_nospace) >= 12 and comp_nospace.startswith(row_nospace):
            score = 90
        elif len(comp_nospace) >= 12 and row_nospace.startswith(comp_nospace):
            score = 85
        elif len(row_nospace) >= 10 and len(comp_nospace) >= 10 and row_nospace[:12] == comp_nospace[:12]:
            score = 75
        else:
            r_tokens = _sig_tokens(row_name)
            if comp_tokens and r_tokens and comp_tokens[0] == r_tokens[0]:
                overlap = len(set(comp_tokens) & set(r_tokens))
                if overlap >= min(2, len(comp_tokens)):
                    score = 60 + overlap

        if score > 0:
            if _close_matches(row, expected_close):
                score += 20
            candidates.append((score, row))

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    best_score, best_row = candidates[0]
    if best_score >= 75:
        return best_row
    return None


def _find_after_close_date(
    rec: IpoRecord,
    *,
    cache_dir: Path,
    client: httpx.Client,
) -> tuple[Optional[str], Optional[dict[str, str]]]:
    """Fallback when ``listing_date`` is missing: scan 1..15 days after ``close_date``.

    For already-listed stocks (FPOs trading on ``close_date``), returns the 3rd
    trading day after ``close_date`` (SEBI T+3 listing timeline).
    """
    if not rec.close_date or not rec.close_date.value:
        return None, None
    try:
        close_dt = date.fromisoformat(rec.close_date.value)
    except ValueError:
        return None, None

    close_rows = _fetch_bhavcopy(close_dt.isoformat(), cache_dir, client)
    already_listed = _match_row(rec, close_rows) is not None

    trading_days_seen = 0
    for offset in range(1, 16):
        probe_dt = (close_dt + timedelta(days=offset)).isoformat()
        rows = _fetch_bhavcopy(probe_dt, cache_dir, client)
        if not rows:
            continue
        trading_days_seen += 1
        matched = _match_row(rec, rows)
        if matched is None:
            continue
        if not already_listed or trading_days_seen >= 3:
            return probe_dt, matched
    return None, None


def enrich_listing_price_from_bhavcopy(
    rec: IpoRecord,
    *,
    cache_dir: Path,
    client: httpx.Client,
) -> bool:
    """Populate ``listing_price``, ``isin`` (and ``listing_date`` via fallback) from BSE Bhavcopy.

    Returns ``True`` if the record was modified.
    """
    has_list_dt = bool(rec.listing_date and rec.listing_date.value)
    need_price = rec.listing_price is None or rec.listing_price.value is None
    need_isin = not rec.isin
    if has_list_dt and not need_price and not need_isin:
        return False

    matched_dt: Optional[str] = None
    matched_row: Optional[dict[str, str]] = None

    if has_list_dt:
        try:
            base_dt = date.fromisoformat(rec.listing_date.value)
        except ValueError:
            return False
        for offset in (0, 1, -1, 2, 3):
            probe_dt = (base_dt + timedelta(days=offset)).isoformat()
            rows = _fetch_bhavcopy(probe_dt, cache_dir, client)
            matched_row = _match_row(rec, rows)
            if matched_row is not None:
                matched_dt = probe_dt
                break
    else:
        matched_dt, matched_row = _find_after_close_date(rec, cache_dir=cache_dir, client=client)

    if matched_row is None:
        return False

    changed = False
    if not has_list_dt and matched_dt:
        rec.listing_date = Provenanced(
            value=matched_dt,
            source="bse",
            source_page=None,
            confidence=0.95,
        )
        rec.status = Provenanced(
            value=IpoStatus.LISTED,
            source="bse",
            source_page=None,
            confidence=0.95,
        )
        changed = True

    if need_price:
        open_p = _parse_float(matched_row.get("OpnPric"))
        if open_p is not None:
            rec.listing_price = Provenanced(
                value=open_p,
                source="bse",
                source_page=None,
                confidence=0.95,
            )
            changed = True

    if rec.listing_day_close is None or rec.listing_day_close.value is None:
        cls_p = _parse_float(matched_row.get("ClsPric"))
        if cls_p is not None:
            rec.listing_day_close = Provenanced(
                value=cls_p,
                source="bse",
                source_page=None,
                confidence=0.95,
            )
            changed = True

    if need_isin:
        isin = (matched_row.get("ISIN") or "").strip() or None
        if isin:
            rec.isin = isin
            changed = True

    scrip_id = (matched_row.get("FinInstrmId") or "").strip()
    if scrip_id.isdigit() and len(scrip_id) >= 5 and (
        not rec.exchange_symbol or len(rec.exchange_symbol) < 5
    ):
        rec.exchange_symbol = scrip_id
        changed = True

    return changed


def backfill_year(
    year: int = 2025,
    json_dir: str | Path = "data/json",
    cache_dir: str | Path = "data/cache/bhavcopy",
) -> None:
    json_dir = Path(json_dir)
    cache_dir = Path(cache_dir)
    records = load_records_from_json(json_dir, year=year)

    to_process = [
        r for r in records
        if r.listing_date.value is not None and r.listing_price.value is None
    ]
    print(f"Loaded {len(records)} records for {year}; {len(to_process)} have listing_date & missing listing_price.")

    updated = 0
    unmatched: list[IpoRecord] = []

    with httpx.Client() as client:
        for rec in to_process:
            if enrich_listing_price_from_bhavcopy(rec, cache_dir=cache_dir, client=client):
                dump_json(rec, json_dir)
                updated += 1
            else:
                unmatched.append(rec)

    print(f"Updated: {updated}/{len(to_process)}")
    if unmatched:
        print(f"Unmatched ({len(unmatched)}):")
        for r in unmatched:
            print(
                f"  - {r.ipo_id} | {r.company_name} | "
                f"sym={r.exchange_symbol} | listed={r.listing_date.value} | "
                f"close={r.listing_day_close.value}"
            )


if __name__ == "__main__":
    backfill_year(2025)
