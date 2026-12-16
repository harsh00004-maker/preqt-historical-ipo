"""SEBI historical Public Issues / Offer Documents collector (1996–present)."""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

from selectolax.parser import HTMLParser

from ..dedup import normalize_company_key
from ..http import RateLimitedClient
from ..models import BoardType, IpoStatus
from .base import HistoricalIssueCandidate, parse_iso_date
from .sebi_pdf import SebiPdfMetadata, fetch_and_parse_sebi_pdf

log = logging.getLogger(__name__)

_SEBI_BASE = "https://www.sebi.gov.in"
_SEBI_LISTING_URL = (
    "https://www.sebi.gov.in/sebiweb/home/HomeAction.do"
    "?doListing=yes&sid=3&ssid=15"
)
_SEBI_AJAX_URL = "https://www.sebi.gov.in/sebiweb/ajax/home/getnewslistinfo.jsp"
# Single-pass Dec->Jan discovery: RHP (smid=11) covers ~80-90% of issues in one scan.
# (Final smid=12 and Draft smid=10 kept commented to avoid 3x Dec->Jan listing passes.)
_SEBI_SMIDS = (
    (11, "RHP", "Red Herring Documents filed with ROC"),
    # (12, "RHP", "Final Offer Documents filed with ROC"),
    # (10, "DRHP", "Draft Offer Documents filed with SEBI"),
)


_DEFAULT_HTML_CACHE_DIR = Path("data/cache/html")


def _extract_sebi_detail(
    http: RateLimitedClient,
    detail_url: str,
    *,
    html_cache_dir: Optional[Path] = _DEFAULT_HTML_CACHE_DIR,
) -> tuple[list[str], list[tuple[str, str]], Optional[str], SebiPdfMetadata]:
    """Fetch a SEBI filing detail page (with local disk cache) to extract PDF links & metadata."""
    lms: list[str] = []
    docs: list[tuple[str, str]] = []
    raw_html: Optional[str] = None
    pdf_meta = SebiPdfMetadata()
    try:
        cache_path: Optional[Path] = None
        if html_cache_dir is not None:
            digest = hashlib.sha1(detail_url.encode("utf-8")).hexdigest()
            cache_path = html_cache_dir / f"{digest}.html"
            if cache_path.exists() and cache_path.stat().st_size > 0:
                raw_html = cache_path.read_text(encoding="utf-8", errors="ignore")

        if raw_html is None:
            resp = http.get(detail_url)
            if resp.status_code >= 400:
                return lms, docs, None, pdf_meta
            raw_html = resp.text
            if cache_path is not None and raw_html:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(raw_html, encoding="utf-8")

        tree = HTMLParser(raw_html)
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if ".pdf" in href.lower():
                full_url = urljoin(_SEBI_BASE, href)
                text = (a.text() or "").lower()
                doc_type = "RHP" if ("rhp" in text or "final" in text) and "draft" not in text else "DRHP"
                docs.append((doc_type, full_url))
        # SEBI detail pages typically embed the PDF in <iframe src=".../?file=/sebi_data/attachdocs/....pdf">
        for iframe in tree.css("iframe[src]"):
            src = (iframe.attributes.get("src") or "").strip()
            qs = parse_qs(urlparse(src).query)
            file_vals = qs.get("file") or []
            candidate_path = file_vals[0] if file_vals else src
            if ".pdf" in candidate_path.lower():
                full_url = urljoin(_SEBI_BASE, candidate_path)
                if not any(u == full_url for _, u in docs):
                    page_text = (tree.root.text() if tree.root else "").lower()
                    doc_type = "RHP" if ("final" in page_text or "prospectus" in page_text) and "draft" not in page_text else "DRHP"
                    docs.append((doc_type, full_url))
        # Prefer RHP over DRHP when multiple PDFs exist on the detail page
        docs.sort(key=lambda d: 0 if d[0] == "RHP" else 1)

        # Look for Merchant Banker / Lead Manager text blocks
        body_text = tree.root.text(separator="\n") if tree.root else ""
        m = re.search(
            r"(?:Lead\s+Manager|Book\s+Running\s+Lead\s+Manager|Merchant\s+Banker)s?\s*[:\-]\s*(.+)",
            body_text,
            re.IGNORECASE,
        )
        if m:
            lms.append(m.group(1).strip())
        if docs:
            pdf_meta = fetch_and_parse_sebi_pdf(http, docs[0][1])
            if pdf_meta.doc_type and docs[0][0] != pdf_meta.doc_type:
                docs[0] = (pdf_meta.doc_type, docs[0][1])
                docs.sort(key=lambda d: 0 if d[0] == "RHP" else 1)
            if not lms:
                lms.extend(pdf_meta.lead_managers)
    except Exception as exc:  # noqa: BLE001
        log.debug("SEBI detail fetch failed for %s: %s", detail_url, exc)
    return lms, docs, raw_html, pdf_meta


class SebiHistoricalCollector:
    name = "sebi"

    def discover_year(
        self,
        http: RateLimitedClient,
        year: int,
        *,
        max_pages: int = 25,
    ) -> list[HistoricalIssueCandidate]:
        candidates: list[HistoricalIssueCandidate] = []
        seen_urls: set[str] = set()
        seen_companies: set[str] = set()

        for smid, default_doc_type, sm_text in _SEBI_SMIDS:
            for page in range(1, max_pages + 1):
                try:
                    if page == 1:
                        url = (
                            f"{_SEBI_LISTING_URL}&smid={smid}"
                            f"&fromDate=01-01-{year}&toDate=31-12-{year}&pageNo=1"
                        )
                        resp = http.get(url)
                    else:
                        resp = http.post(
                            _SEBI_AJAX_URL,
                            data={
                                "nextValue": "1",
                                "next": "n",
                                "search": "",
                                "fromDate": f"01-01-{year}",
                                "toDate": f"31-12-{year}",
                                "fromYear": "",
                                "toYear": "",
                                "deptId": "-1",
                                "sid": "3",
                                "ssid": "15",
                                "smid": str(smid),
                                "ssidhidden": "15",
                                "intmid": "-1",
                                "sText": "Filings",
                                "ssText": "Public Issues",
                                "smText": sm_text,
                                "doDirect": str(page - 1),
                            },
                            headers={"Referer": f"{_SEBI_LISTING_URL}&smid={smid}"},
                        )
                    if resp.status_code >= 400:
                        log.warning(
                            "SEBI listing returned %s for %d smid=%d page %d",
                            resp.status_code,
                            year,
                            smid,
                            page,
                        )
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

                        raw_title = link_el.text(strip=True) or cols[1]
                        if re.search(
                            r"\b(?:addendum|corrigendum|public\s+notice|notice\s+to\s+investors|changes\s+in\s+drhp|reit|invit|real\s+estate\s+investment\s+trust|infrastructure\s+investment\s+trust)\b",
                            raw_title,
                            re.IGNORECASE,
                        ):
                            continue
                        title = re.sub(
                            r"\s*[-–]\s*(?:PDF|DRHP|RHP|Final\s+Prospectus|Red\s+Herring\s+Prospectus|Draft\s+Red\s+Herring\s+Prospectus|Prospectus)\s*$",
                            "",
                            raw_title,
                            flags=re.IGNORECASE,
                        ).strip()
                        comp_key = normalize_company_key(title)
                        if comp_key and comp_key in seen_companies:
                            log.debug("Skipping %s for %s (already collected)", default_doc_type, title)
                            page_hits += 1
                            continue
                        board = BoardType.SME if "sme" in title.lower() else BoardType.MAINBOARD
                        ident = re.sub(r"[^a-zA-Z0-9]+", "-", detail_url.rsplit("/", 1)[-1]).strip("-")[:60]

                        lms, docs, raw_detail, pdf_meta = _extract_sebi_detail(http, detail_url)
                        if docs and not pdf_meta.doc_type:
                            docs[0] = (default_doc_type, docs[0][1])
                        if comp_key:
                            seen_companies.add(comp_key)
                        candidates.append(
                            HistoricalIssueCandidate(
                                company_name=title,
                                year=year,
                                source="sebi",
                                source_identifier=ident or f"sebi-{year}-{len(candidates)+1}",
                                source_url=detail_url,
                                board_type=board,
                                status=IpoStatus.LISTED,
                                issue_type=pdf_meta.issue_type,
                                open_date=pdf_meta.open_date,
                                close_date=pdf_meta.close_date,
                                allotment_date=pdf_meta.allotment_date,
                                refund_date=pdf_meta.refund_date,
                                credit_date=pdf_meta.credit_date,
                                listing_date=pdf_meta.listing_date,
                                issue_size_cr=pdf_meta.issue_size_cr,
                                fresh_issue_size_cr=pdf_meta.fresh_issue_size_cr,
                                offer_for_sale_size_cr=pdf_meta.offer_for_sale_size_cr,
                                price_band_low=pdf_meta.price_band_low,
                                price_band_high=pdf_meta.price_band_high,
                                issue_price_final=pdf_meta.issue_price_final,
                                face_value=pdf_meta.face_value,
                                lot_size=pdf_meta.lot_size,
                                qib_reservation=pdf_meta.qib_reservation,
                                nii_reservation=pdf_meta.nii_reservation,
                                retail_reservation=pdf_meta.retail_reservation,
                                employee_reservation=pdf_meta.employee_reservation,
                                incorporation_year=pdf_meta.incorporation_year,
                                registered_office=pdf_meta.registered_office,
                                company_website=pdf_meta.company_website,
                                company_about=pdf_meta.company_about,
                                industry=pdf_meta.industry,
                                promoters=pdf_meta.promoters,
                                pre_issue_promoter_holding=pdf_meta.pre_issue_promoter_holding,
                                post_issue_promoter_holding=pdf_meta.post_issue_promoter_holding,
                                objects_of_issue=pdf_meta.objects_of_issue,
                                financials=pdf_meta.financials,
                                listed_at=pdf_meta.listed_at,
                                lead_managers=lms,
                                registrar=pdf_meta.registrar,
                                market_maker=pdf_meta.market_maker,
                                documents=docs,
                                raw_payload=raw_detail or resp.text,
                                raw_ext="html",
                                extras={"sebi_filing_date": date_str} if date_str else {},
                            )
                        )
                        page_hits += 1

                    if page_hits == 0:
                        break
                except Exception as exc:  # noqa: BLE001
                    log.warning("SEBI collector failed for %d smid=%d page %d: %s", year, smid, page, exc)
                    break

        # Prefer RHP candidates ahead of DRHP candidates
        candidates.sort(
            key=lambda c: 0 if any(dt == "RHP" for dt, _ in c.documents) else 1
        )
        log.info("SEBI discovered %d issues for %d", len(candidates), year)
        return candidates
