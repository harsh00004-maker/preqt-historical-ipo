"""BSE historical Public Issues / IPO collector."""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from ..http import RateLimitedClient
from ..models import BoardType, IpoStatus
from .base import HistoricalIssueCandidate, parse_float, parse_iso_date

log = logging.getLogger(__name__)

_BSE_PUBLIC_ISSUE_API = "https://api.bseindia.com/BseIndiaAPI/api/PublicIssue/w"
_BSE_HEADERS = {
    "Referer": "https://www.bseindia.com/markets/PublicIssues/IPOIssues_new.aspx",
    "Origin": "https://www.bseindia.com",
    "Accept": "application/json, text/plain, */*",
}


def _parse_bse_item(item: dict[str, Any], year: int) -> Optional[HistoricalIssueCandidate]:
    company = (item.get("CompName") or item.get("CompanyName") or "").strip()
    if not company:
        return None
    open_dt = parse_iso_date(item.get("OpenDate") or item.get("StartDate"))
    close_dt = parse_iso_date(item.get("CloseDate") or item.get("EndDate"))
    list_dt = parse_iso_date(item.get("ListingDate"))
    ref_dt = open_dt or list_dt or close_dt
    if not ref_dt or not ref_dt.startswith(str(year)):
        return None

    platform = str(item.get("Platform") or item.get("Segment") or "").upper()
    board = BoardType.SME if "SME" in platform else BoardType.MAINBOARD
    scrip_cd = str(item.get("ScripCd") or item.get("ScripCode") or "").strip() or None
    isin = str(item.get("ISIN") or "").strip() or None

    lms: list[str] = []
    for k in ("LeadManager", "MerchantBanker", "BRLM"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            lms.append(v.strip())

    ident = scrip_cd or isin or company.lower().replace(" ", "-")
    return HistoricalIssueCandidate(
        company_name=company,
        year=year,
        source="bse",
        source_identifier=ident,
        source_url="https://www.bseindia.com/markets/PublicIssues/IPOIssues_new.aspx",
        board_type=board,
        status=IpoStatus.LISTED if list_dt else IpoStatus.CLOSED,
        open_date=open_dt,
        close_date=close_dt,
        listing_date=list_dt,
        issue_size_cr=parse_float(item.get("IssueSize")),
        price_band_low=parse_float(item.get("LowerPrice")),
        price_band_high=parse_float(item.get("UpperPrice")),
        issue_price_final=parse_float(item.get("IssuePrice")),
        isin=isin,
        exchange_symbol=scrip_cd,
        listed_at=["BSE_SME"] if board == BoardType.SME else ["BSE"],
        lead_managers=lms,
        raw_payload=json.dumps(item, ensure_ascii=False),
        raw_ext="json",
    )


class BseHistoricalCollector:
    name = "bse"

    def discover_year(self, http: RateLimitedClient, year: int) -> list[HistoricalIssueCandidate]:
        candidates: list[HistoricalIssueCandidate] = []
        try:
            resp = http.get(
                _BSE_PUBLIC_ISSUE_API,
                params={"Type": "Past", "Year": str(year)},
                headers=_BSE_HEADERS,
            )
            if resp.status_code >= 400:
                log.warning("BSE API returned %s for year %d", resp.status_code, year)
                return []
            data = resp.json()
            rows = data if isinstance(data, list) else data.get("Table", [])
            for item in rows:
                if isinstance(item, dict):
                    cand = _parse_bse_item(item, year)
                    if cand is not None:
                        candidates.append(cand)
        except Exception as exc:  # noqa: BLE001
            log.warning("BSE collector failed for year %d: %s", year, exc)
        log.info("BSE discovered %d issues for %d", len(candidates), year)
        return candidates
