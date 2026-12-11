"""AIBI (Association of Investment Bankers of India) historical BRLM/IPO collector."""
from __future__ import annotations

import logging
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

from ..http import RateLimitedClient
from ..models import BoardType, IpoStatus
from .base import HistoricalIssueCandidate, parse_float, parse_iso_date

log = logging.getLogger(__name__)

_AIBI_BASE = "https://www.aibi.org.in"
_AIBI_IPO_URL = "https://www.aibi.org.in/ipo-track-record"


class AibiHistoricalCollector:
    name = "aibi"

    def discover_year(self, http: RateLimitedClient, year: int) -> list[HistoricalIssueCandidate]:
        candidates: list[HistoricalIssueCandidate] = []
        try:
            resp = http.get(_AIBI_IPO_URL)
            if resp.status_code >= 400:
                log.warning("AIBI returned %s for year %d", resp.status_code, year)
                return []
            tree = HTMLParser(resp.text)
            for idx, tr in enumerate(tree.css("table tbody tr"), start=1):
                cols = [td.text(strip=True) for td in tr.css("td")]
                if len(cols) < 3:
                    continue
                company = cols[0]
                dt = parse_iso_date(cols[1])
                if not dt or not dt.startswith(str(year)):
                    continue
                lms = [cols[2]] if cols[2] else []
                size_cr = parse_float(cols[3]) if len(cols) > 3 else None
                link = tr.css_first("a[href]")
                src_url = urljoin(_AIBI_BASE, link.attributes["href"]) if link else _AIBI_IPO_URL
                candidates.append(
                    HistoricalIssueCandidate(
                        company_name=company,
                        year=year,
                        source="aibi",
                        source_identifier=f"aibi-{year}-{idx}",
                        source_url=src_url,
                        board_type=BoardType.MAINBOARD,
                        status=IpoStatus.LISTED,
                        listing_date=dt,
                        issue_size_cr=size_cr,
                        lead_managers=lms,
                        raw_payload=tr.html,
                        raw_ext="html",
                    )
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("AIBI collector failed for year %d: %s", year, exc)
        log.info("AIBI discovered %d issues for %d", len(candidates), year)
        return candidates
