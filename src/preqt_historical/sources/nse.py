"""NSE historical IPO / Public Issue collector."""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from ..http import RateLimitedClient
from ..models import BoardType, IpoStatus
from .base import HistoricalIssueCandidate, parse_float, parse_iso_date

log = logging.getLogger(__name__)

_NSE_HOME = "https://www.nseindia.com/"
_NSE_PAST_ISSUES_API = "https://www.nseindia.com/api/ipo-past-issues"
_NSE_HEADERS = {
    "Referer": "https://www.nseindia.com/market-data/all-upcoming-issues-ipo",
    "Accept": "application/json, text/plain, */*",
}


def _year_of(*dates: Optional[str]) -> Optional[int]:
    for d in dates:
        if d and len(d) >= 4 and d[:4].isdigit():
            return int(d[:4])
    return None


def _parse_nse_item(item: dict[str, Any], year: int) -> Optional[HistoricalIssueCandidate]:
    company = (
        item.get("companyName")
        or item.get("company_name")
        or item.get("symbol")
        or ""
    ).strip()
    if not company:
        return None

    open_dt = parse_iso_date(item.get("issueStartDate") or item.get("biddingStartDate"))
    close_dt = parse_iso_date(item.get("issueEndDate") or item.get("biddingEndDate"))
    list_dt = parse_iso_date(item.get("listingDate"))
    item_year = _year_of(open_dt, list_dt, close_dt)
    if item_year != year:
        return None

    series = str(item.get("series") or item.get("segment") or "").upper()
    board = BoardType.SME if "SME" in series or "EMERGE" in series else BoardType.MAINBOARD
    symbol = (item.get("symbol") or "").strip() or None
    isin = (item.get("isin") or "").strip() or None

    # Price band can be "100 - 105" or numeric fields
    p_low = parse_float(item.get("minPrice"))
    p_high = parse_float(item.get("maxPrice"))
    price_band = str(item.get("issuePrice") or item.get("priceBand") or "")
    if p_low is None and "-" in price_band:
        parts = price_band.split("-", 1)
        p_low = parse_float(parts[0])
        p_high = parse_float(parts[1])
    elif p_high is None:
        p_high = parse_float(price_band)

    lead_mgrs: list[str] = []
    for k in ("leadManagers", "bookRunningLeadManagers", "merchantBanker"):
        val = item.get(k)
        if isinstance(val, list):
            lead_mgrs.extend(str(x) for x in val if x)
        elif isinstance(val, str) and val.strip():
            lead_mgrs.append(val.strip())

    ident = symbol or isin or company.lower().replace(" ", "-")
    return HistoricalIssueCandidate(
        company_name=company,
        year=year,
        source="nse",
        source_identifier=ident,
        source_url=f"https://www.nseindia.com/market-data/issue-information?symbol={symbol}" if symbol else _NSE_PAST_ISSUES_API,
        board_type=board,
        status=IpoStatus.LISTED if list_dt else IpoStatus.CLOSED,
        open_date=open_dt,
        close_date=close_dt,
        listing_date=list_dt,
        issue_size_cr=parse_float(item.get("issueSize") or item.get("totalIssueSize")),
        price_band_low=p_low,
        price_band_high=p_high,
        issue_price_final=parse_float(item.get("finalIssuePrice") or item.get("issuePrice")),
        isin=isin,
        exchange_symbol=symbol,
        listed_at=["NSE_EMERGE"] if board == BoardType.SME else ["NSE"],
        lead_managers=lead_mgrs,
        raw_payload=json.dumps(item, ensure_ascii=False),
        raw_ext="json",
    )


class NseHistoricalCollector:
    name = "nse"

    def discover_year(self, http: RateLimitedClient, year: int) -> list[HistoricalIssueCandidate]:
        http.warm_session(_NSE_HOME)
        candidates: list[HistoricalIssueCandidate] = []
        try:
            resp = http.get(_NSE_PAST_ISSUES_API, headers=_NSE_HEADERS)
            if resp.status_code >= 400:
                log.warning("NSE past issues API returned %s for year %d", resp.status_code, year)
                return []
            data = resp.json()
            rows = data if isinstance(data, list) else data.get("data", [])
            for item in rows:
                if isinstance(item, dict):
                    cand = _parse_nse_item(item, year)
                    if cand is not None:
                        candidates.append(cand)
        except Exception as exc:  # noqa: BLE001
            log.warning("NSE collector failed for year %d: %s", year, exc)
        log.info("NSE discovered %d issues for %d", len(candidates), year)
        return candidates
