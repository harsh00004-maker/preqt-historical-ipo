"""SEBI historical Public Issues / Offer Documents collector (1996–present)."""
from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

from ..http import RateLimitedClient
from ..models import BoardType, IpoStatus
from .base import HistoricalIssueCandidate, parse_iso_date

log = logging.getLogger(__name__)

_SEBI_BASE = "https://www.sebi.gov.in"
# SEBI Public Issues -> Draft / Final Offer Documents listing
_SEBI_LISTING_URL = (
    "https://www.sebi.gov.in/sebiweb/home/HomeAction.do"
    "?doListing=yes&sid=3&ssid=15&smid=10"
)


def _extract_sebi_detail(
    http: RateLimitedClient,
    detail_url: str,
) -> tuple[list[str], list[tuple[str, str]], Optional[str]]:
    """Fetch a SEBI filing detail page to extract PDF links & Merchant Bankers."""
    lms: list[str] = []
    docs: list[tuple[str, str]] = []
    raw_html: Optional[str] = None
    try:
        resp = http.get(detail_url)
        if resp.status_code >= 400:
            return lms, docs, None
        raw_html = resp.text
        tree = HTMLParser(raw_html)
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if ".pdf" in href.lower():
                full_url = urljoin(_SEBI_BASE, href)
                text = (a.text() or "").lower()
                doc_type = "RHP" if "rhp" in text or "final" in text else "DRHP"
                docs.append((doc_type, full_url))
        # Look for Merchant Banker / Lead Manager text blocks
        body_text = tree.root.text(separator="\n") if tree.root else ""
        m = re.search(
            r"(?:Lead\s+Manager|Book\s+Running\s+Lead\s+Manager|Merchant\s+Banker)s?\s*[:\-]\s*(.+)",
            body_text,
            re.IGNORECASE,
        )
        if m:
            lms.append(m.group(1).strip())
    except Exception as exc:  # noqa: BLE001
        log.debug("SEBI detail fetch failed for %s: %s", detail_url, exc)
    return lms, docs, raw_html


class SebiHistoricalCollector:
    name = "sebi"

    def discover_year(
        self,
        http: RateLimitedClient,
        year: int,
        *,
        max_pages: int = 5,
    ) -> list[HistoricalIssueCandidate]:
        candidates: list[HistoricalIssueCandidate] = []
        seen_urls: set[str] = set()

        for page in range(1, max_pages + 1):
            url = (
                f"{_SEBI_LISTING_URL}&fromDate=01-01-{year}&toDate=31-12-{year}"
                f"&pageNo={page}"
            )
            try:
                resp = http.get(url)
                if resp.status_code >= 400:
                    log.warning("SEBI listing returned %s for %d page %d", resp.status_code, year, page)
                    break
                tree = HTMLParser(resp.text)
                rows = tree.css("table tbody tr")
                if not rows:
                    break

                page_hits = 0
                for tr in rows:
                    cols = [td.text(strip=True) for td in tr.css("td")]
                    if len(cols) < 2:
                        continue
                    date_str = parse_iso_date(cols[0])
                    if date_str and not date_str.startswith(str(year)):
                        continue
                    link_el = tr.css_first("a[href]")
                    if not link_el:
                        continue
                    href = (link_el.attributes.get("href") or "").strip()
                    detail_url = urljoin(_SEBI_BASE, href)
                    if detail_url in seen_urls:
                        continue
                    seen_urls.add(detail_url)

                    title = link_el.text(strip=True) or cols[1]
                    board = BoardType.SME if "sme" in title.lower() else BoardType.MAINBOARD
                    ident = re.sub(r"[^a-zA-Z0-9]+", "-", detail_url.rsplit("/", 1)[-1]).strip("-")[:60]

                    lms, docs, raw_detail = _extract_sebi_detail(http, detail_url)
                    candidates.append(
                        HistoricalIssueCandidate(
                            company_name=title,
                            year=year,
                            source="sebi",
                            source_identifier=ident or f"sebi-{year}-{len(candidates)+1}",
                            source_url=detail_url,
                            board_type=board,
                            status=IpoStatus.LISTED,
                            open_date=date_str,
                            lead_managers=lms,
                            documents=docs,
                            raw_payload=raw_detail or resp.text,
                            raw_ext="html",
                        )
                    )
                    page_hits += 1

                if page_hits == 0:
                    break
            except Exception as exc:  # noqa: BLE001
                log.warning("SEBI collector failed for %d page %d: %s", year, page, exc)
                break

        log.info("SEBI discovered %d issues for %d", len(candidates), year)
        return candidates
