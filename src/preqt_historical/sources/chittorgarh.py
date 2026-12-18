"""Chittorgarh historical SME IPO collector (with RHP/DRHP PDF links and BRLM)."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

from selectolax.parser import HTMLParser

from ..http import RateLimitedClient
from ..models import BoardType, Exchange, IpoStatus
from .base import HistoricalIssueCandidate, parse_float, parse_iso_date

log = logging.getLogger(__name__)

_CHITTORGARH_BASE = "https://www.chittorgarh.com"
_CHITTORGARH_REPORT_API = (
    "https://webnodejs.chittorgarh.com/cloud/report/data-read/82/{page}/12/{year}/{fy}/0/sme/0"
)
_CHITTORGARH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Origin": _CHITTORGARH_BASE,
    "Referer": f"{_CHITTORGARH_BASE}/",
}
_DEFAULT_HTML_CACHE_DIR = Path("data/cache/chittorgarh")


def _fy_pair(year: int) -> tuple[str, str]:
    prev_fy = f"{year - 1}-{str(year)[-2:]}"
    curr_fy = f"{year}-{str(year + 1)[-2:]}"
    return prev_fy, curr_fy


def _strip_html(raw: str) -> str:
    return re.sub(r"<[^>]+>", "", raw or "").strip()


def _extract_detail_url(company_html: str) -> Optional[str]:
    m = re.search(r'href=["\']([^"\']+)["\']', company_html or "")
    if not m:
        return None
    href = m.group(1).strip()
    return href if href.startswith("http") else f"{_CHITTORGARH_BASE}{href}"


def _parse_listed_at(listing_at: str) -> list[Exchange]:
    upper = (listing_at or "").upper()
    exchanges: list[Exchange] = []
    if "NSE" in upper:
        exchanges.append("NSE_EMERGE")
    if "BSE" in upper:
        exchanges.append("BSE_SME")
    return exchanges or ["NSE_EMERGE"]


def _extract_pdfs_from_detail(
    http: RateLimitedClient,
    detail_url: str,
    *,
    cache_dir: Path = _DEFAULT_HTML_CACHE_DIR,
) -> list[tuple[str, str]]:
    slug = detail_url.rstrip("/").split("/")[-2] if "/" in detail_url.rstrip("/") else "detail"
    cache_path = cache_dir / f"{slug}.html"
    html: Optional[str] = None
    if cache_path.exists() and cache_path.stat().st_size > 0:
        html = cache_path.read_text(encoding="utf-8", errors="ignore")

    if html is None:
        resp = http.get(detail_url, headers=_CHITTORGARH_HEADERS)
        if resp.status_code >= 400:
            return []
        html = resp.text
        if html:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(html, encoding="utf-8")

    tree = HTMLParser(html)
    candidate_urls: list[tuple[str, str]] = []
    for a in tree.css("a[href]"):
        href = (a.attributes.get("href") or "").strip()
        if ".pdf" in href.lower():
            candidate_urls.append((href, (a.text() or "").lower()))

    # Next.js SSR HTML often embeds PDF URLs inside __next_f script payloads rather than <a> tags
    unescaped = html.replace("\\/", "/")
    for url in re.findall(r'https?://[^\s"\'<>\\]+\.pdf', unescaped, re.IGNORECASE):
        candidate_urls.append((url, ""))

    docs: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for href, low_text in candidate_urls:
        href = href.replace("https://nsearchives.nseindia.com/", "https://nsearchives.nseindia.in/")
        low_href = href.lower()
        # Skip anchor investor reports or non-offer documents
        if "anchor" in low_href or "anchor" in low_text:
            continue
        if href in seen_urls:
            continue
        seen_urls.add(href)
        is_drhp = "drhp" in low_href or "drhp" in low_text or "draft" in low_text
        doc_type = "DRHP" if is_drhp else "RHP"
        docs.append((doc_type, href))

    docs.sort(key=lambda d: 0 if d[0] == "RHP" else 1)
    return docs[:1]


def _parse_chittorgarh_row(
    row: dict[str, Any],
    year: int,
    http: RateLimitedClient,
    *,
    cache_dir: Path,
) -> Optional[HistoricalIssueCandidate]:
    open_dt = parse_iso_date(str(row.get("~Issue_Open_Date") or row.get("Opening Date") or ""))
    close_dt = parse_iso_date(str(row.get("~IssueCloseDate") or row.get("Closing Date") or ""))
    list_dt = parse_iso_date(str(row.get("~ListingDate") or row.get("Listing Date") or ""))

    ref_dt = open_dt or list_dt or close_dt
    if not ref_dt or not ref_dt.startswith(str(year)):
        return None

    company_html = str(row.get("Company") or "")
    company = re.sub(r"\s+IPO$", "", _strip_html(company_html), flags=re.IGNORECASE).strip()
    if not company:
        return None

    detail_url = _extract_detail_url(company_html) or _CHITTORGARH_BASE
    isin = str(row.get("~isin") or "").strip().upper() or None
    nse_sym = str(row.get("~nse_symbol") or "").strip().upper() or None
    bse_code = str(row.get("~bse_script_code") or "").strip() or None
    symbol = nse_sym or bse_code

    issue_price = parse_float(str(row.get("Issue Price (Rs.)") or ""))
    issue_size = parse_float(
        str(
            row.get("Total Issue Amount (Incl.Firm reservations) (Rs.cr.)")
            or row.get("Issue Amount (Rs.cr.)")
            or ""
        )
    )

    lm_raw = _strip_html(str(row.get("Left Lead Manager") or ""))
    lms = [lm.strip() for lm in lm_raw.split(",") if lm.strip()] if lm_raw else []
    listed_at = _parse_listed_at(str(row.get("Listing at") or ""))

    docs: list[tuple[str, str]] = []
    if detail_url != _CHITTORGARH_BASE:
        try:
            docs = _extract_pdfs_from_detail(http, detail_url, cache_dir=cache_dir)
        except Exception as exc:  # noqa: BLE001
            log.debug("Chittorgarh detail fetch failed for %s: %s", detail_url, exc)

    ident = isin or symbol or str(row.get("~URLRewrite_Folder_Name") or company.lower().replace(" ", "-"))
    return HistoricalIssueCandidate(
        company_name=company,
        year=year,
        source="chittorgarh",
        source_identifier=f"ch-{ident}",
        source_url=detail_url,
        board_type=BoardType.SME,
        status=IpoStatus.LISTED if list_dt else IpoStatus.CLOSED,
        open_date=open_dt,
        close_date=close_dt,
        listing_date=list_dt,
        issue_size_cr=issue_size,
        issue_price_final=issue_price,
        isin=isin,
        exchange_symbol=symbol,
        listed_at=listed_at,
        lead_managers=lms,
        documents=docs,
        raw_payload=json.dumps(row, ensure_ascii=False),
        raw_ext="json",
    )


class ChittorgarhHistoricalCollector:
    """Collect historical SME IPOs (including NSE Emerge) from Chittorgarh."""

    name = "chittorgarh"

    def discover_year(
        self,
        http: RateLimitedClient,
        year: int,
        *,
        cache_dir: Path = _DEFAULT_HTML_CACHE_DIR,
    ) -> list[HistoricalIssueCandidate]:
        candidates: list[HistoricalIssueCandidate] = []
        seen_keys: set[str] = set()

        try:
            for fy in _fy_pair(year):
                for page in range(1, 25):
                    url = _CHITTORGARH_REPORT_API.format(page=page, year=year, fy=fy)
                    resp = http.get(url, headers=_CHITTORGARH_HEADERS)
                    if resp.status_code >= 400:
                        break
                    payload = resp.json()
                    rows = payload.get("reportTableData") or []
                    if not rows:
                        break
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        dedup_key = (
                            str(row.get("~isin") or "").strip().upper()
                            or str(row.get("~URLRewrite_Folder_Name") or "").strip().lower()
                        )
                        if dedup_key and dedup_key in seen_keys:
                            continue
                        cand = _parse_chittorgarh_row(row, year, http, cache_dir=cache_dir)
                        if cand is not None:
                            if dedup_key:
                                seen_keys.add(dedup_key)
                            candidates.append(cand)
        except Exception as exc:  # noqa: BLE001
            log.warning("Chittorgarh collector failed for year %d: %s", year, exc)

        log.info("Chittorgarh discovered %d SME issues for %d", len(candidates), year)
        return candidates
