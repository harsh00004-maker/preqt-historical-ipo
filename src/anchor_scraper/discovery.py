"""BSE-first official document discovery for Anchor Investor allocations."""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

from .models import AnchorDocumentCandidate
from .utils import (
    BSE_HEADERS,
    BSE_HOME,
    BSE_ISSUE_DETAIL_API,
    BSE_LANDING_NG_API,
    IpoInputRecord,
    RateLimitedClient,
    parse_iso_date,
)

log = logging.getLogger(__name__)

_BSE_NOTICE_PAGE = "https://www.bseindia.com/markets/MarketInfo/DispNewNoticesCirculars.aspx"
_BSE_ANN_API = "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
_BSE_ATTACH_LIVE = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"
_BSE_ATTACH_HIS = "https://www.bseindia.com/xml-data/corpfiling/AttachHis/"
_NSE_HOME = "https://www.nseindia.in/"
_NSE_IPO_DETAIL_API = "https://www.nseindia.in/api/ipo-detail"
_NSE_WARMED_CLIENTS: set[int] = set()

_ANCHOR_TERMS = (
    "anchor investor",
    "anchor investors",
    "anchor allocation",
    "anchor investor allocation",
    "allocation to anchor",
    "anchor portion",
    "anchor bidding",
)


def _clean_company_query(name: str) -> str:
    cleaned = re.sub(r"\b(?:limited|ltd\.?|private|pvt\.?)\b", "", name, flags=re.I)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_ipo_no_from_record(record: IpoInputRecord) -> Optional[str]:
    for sr in record.source_references:
        url = sr.get("source_url") or ""
        if sr.get("source") == "bse" and "IPONo=" in url:
            after = url.split("IPONo=", 1)[1].split("&", 1)[0].strip()
            if after.isdigit():
                return after
    return None


def _lookup_ipo_no_via_bse(http: RateLimitedClient, record: IpoInputRecord) -> Optional[str]:
    """Query BSE HomePage_Issues_BBS_Landing_ng by company name when IPONo is missing."""
    query = _clean_company_query(record.company_name)
    if not query:
        return None
    # Use first 2-3 significant words for broader BSE substring match
    words = [w for w in query.split() if len(w) >= 2]
    search_term = " ".join(words[:3]) if words else query
    try:
        resp = http.get(
            BSE_LANDING_NG_API,
            params={
                "flag": "2",
                "scrip_Name": search_term,
                "Start_DT": "",
                "end_dt": "",
                "IR_FLAG": "",
            },
            headers=BSE_HEADERS,
        )
        if resp.status_code >= 400 or not resp.text:
            return None
        data = resp.json()
        rows = data if isinstance(data, list) else data.get("Table", [])
        target_norm = _clean_company_query(record.company_name).lower()
        for item in rows:
            if not isinstance(item, dict):
                continue
            sname = _clean_company_query(str(item.get("Scrip_Name") or "")).lower()
            if not sname:
                continue
            if target_norm == sname or target_norm in sname or sname in target_norm:
                ipo_no = item.get("IPO_NO") or item.get("IPONo")
                if ipo_no is not None and str(ipo_no).strip().isdigit():
                    return str(ipo_no).strip()
    except Exception as exc:  # noqa: BLE001
        log.debug("BSE IPONo lookup failed for %s: %s", record.company_name, exc)
    return None


def _classify_notice_priority(subject: str) -> Optional[tuple[int, str]]:
    low = subject.lower()
    if any(term in low for term in _ANCHOR_TERMS) or "anchor" in low:
        return 1, "bse_notice"
    if "basis of allotment" in low:
        return 2, "bse_basis"
    if "allotment" in low or "public issue" in low:
        return 3, "bse_announcement"
    return None


def _fetch_notice_attachments(
    http: RateLimitedClient,
    notice_no: str,
) -> list[tuple[str, str]]:
    """Return ``(link_text, attachment_url)`` pairs from a BSE notice page."""
    page_url = f"{_BSE_NOTICE_PAGE}?page={notice_no}"
    try:
        resp = http.get(page_url, headers={"User-Agent": BSE_HEADERS["User-Agent"]})
        if resp.status_code >= 400 or not resp.text:
            return []
        tree = HTMLParser(resp.text)
        out: list[tuple[str, str]] = []
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if not href:
                continue
            low = href.lower()
            if "downloadattach" in low or low.endswith(".pdf") or low.endswith(".zip"):
                full = urljoin(page_url, href)
                txt = (a.text(strip=True) or notice_no).strip()
                if all(u != full for _, u in out):
                    out.append((txt, full))
        return out
    except Exception as exc:  # noqa: BLE001
        log.debug("Failed fetching BSE notice %s: %s", notice_no, exc)
        return []


def _discover_from_bse_announcements(
    http: RateLimitedClient,
    record: IpoInputRecord,
) -> list[AnchorDocumentCandidate]:
    """Search BSE corporate announcements for Anchor / Basis of Allotment filings."""
    scrip = (record.exchange_symbol or "").strip()
    if not scrip or not scrip.isdigit():
        return []

    ref_date_str = record.open_date or record.listing_date or record.close_date
    if not ref_date_str:
        return []
    try:
        ref_dt = datetime.strptime(ref_date_str[:10], "%Y-%m-%d")
    except ValueError:
        return []

    prev_dt = (ref_dt - timedelta(days=10)).strftime("%Y%m%d")
    to_dt = (ref_dt + timedelta(days=20)).strftime("%Y%m%d")
    candidates: list[AnchorDocumentCandidate] = []
    try:
        resp = http.get(
            _BSE_ANN_API,
            params={
                "pageno": 1,
                "strCat": "-1",
                "strPrevDate": prev_dt,
                "strScrip": scrip,
                "strSearch": "P",
                "strToDate": to_dt,
                "strType": "C",
                "subcategory": "-1",
            },
            headers=BSE_HEADERS,
        )
        if resp.status_code >= 400 or not resp.text:
            return []
        rows = resp.json().get("Table", [])
        for row in rows:
            if not isinstance(row, dict):
                continue
            headline = str(row.get("HEADLINE") or row.get("NEWSSUB") or "").strip()
            attach = str(row.get("ATTACHMENTNAME") or "").strip()
            if not attach:
                continue
            classified = _classify_notice_priority(headline)
            if classified is None:
                continue
            priority, source = classified
            doc_dt = parse_iso_date(str(row.get("NEWS_DT") or "")[:10])
            attach_url = urljoin(_BSE_ATTACH_LIVE, attach)
            candidates.append(
                AnchorDocumentCandidate(
                    ipo_id=record.ipo_id,
                    company_name=record.company_name,
                    source=source,
                    priority=priority,
                    title=headline or attach,
                    url=attach_url,
                    document_date=doc_dt,
                )
            )
    except Exception as exc:  # noqa: BLE001
        log.debug("BSE announcements lookup failed for %s (%s): %s", record.company_name, scrip, exc)
    return candidates


def discover_anchor_documents(
    http: RateLimitedClient,
    record: IpoInputRecord,
    *,
    warmed: bool = False,
) -> list[AnchorDocumentCandidate]:
    """Discover official Anchor Investor documents for ``record`` in BSE-first priority order."""
    if not warmed:
        http.warm_session(BSE_HOME, headers={"User-Agent": BSE_HEADERS["User-Agent"]})

    candidates: list[AnchorDocumentCandidate] = []
    seen_urls: set[str] = set()

    def _add(cand: AnchorDocumentCandidate) -> None:
        if cand.url not in seen_urls:
            seen_urls.add(cand.url)
            candidates.append(cand)

    ipo_no = _extract_ipo_no_from_record(record) or _lookup_ipo_no_via_bse(http, record)
    if ipo_no:
        try:
            resp = http.get(BSE_ISSUE_DETAIL_API, params={"IPO_NO": ipo_no}, headers=BSE_HEADERS)
            if resp.status_code < 400 and resp.text:
                data = resp.json()
                notices = data.get("IPONO_4") or []
                for n in notices:
                    if not isinstance(n, dict):
                        continue
                    subject = str(n.get("SUBJECT") or "").strip()
                    notice_no = str(n.get("NOTICE_NO") or "").strip()
                    if not notice_no:
                        continue
                    classified = _classify_notice_priority(subject)
                    if classified is None:
                        continue
                    priority, source = classified
                    doc_dt = parse_iso_date(str(n.get("NOTICE_DATE") or "").split(" ")[0])
                    attachments = _fetch_notice_attachments(http, notice_no)
                    for txt, att_url in attachments:
                        _add(
                            AnchorDocumentCandidate(
                                ipo_id=record.ipo_id,
                                company_name=record.company_name,
                                source=source,
                                priority=priority,
                                title=f"{subject} ({txt})" if txt and txt != notice_no else subject,
                                url=att_url,
                                notice_no=notice_no,
                                document_date=doc_dt,
                                page_url=f"{_BSE_NOTICE_PAGE}?page={notice_no}",
                            )
                        )
        except Exception as exc:  # noqa: BLE001
            log.debug("BSE GetMkt_ISSUE_BBS_IPO failed for %s (IPONo=%s): %s", record.company_name, ipo_no, exc)

    # Secondary BSE corporate announcements check if no Priority 1 document yet
    if not any(c.priority == 1 for c in candidates):
        for c in _discover_from_bse_announcements(http, record):
            _add(c)

    # Secondary NSE ipo-detail check (covers NSE Emerge SMEs and NSE-led IPOs)
    if not any(c.priority == 1 for c in candidates):
        for c in _discover_from_nse(http, record):
            _add(c)

    candidates.sort(key=lambda c: (c.priority, c.notice_no or "", c.url))
    return candidates


_CHITTORGARH_BASE = "https://www.chittorgarh.com"
_CHITTORGARH_REPORT_ALL_API = (
    "https://webnodejs.chittorgarh.com/cloud/report/data-read/82/{page}/12/{year}/{fy}/0/all/0"
)
_CHITTORGARH_HEADERS = {
    "User-Agent": BSE_HEADERS["User-Agent"],
    "Origin": _CHITTORGARH_BASE,
    "Referer": f"{_CHITTORGARH_BASE}/",
}
_CHITTORGARH_INDEX_CACHE: dict[int, list[dict[str, str]]] = {}


_NSE_EQUITY_CSV_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
_NSE_ISIN_MAP_CACHE: Optional[dict[str, str]] = None


def _load_nse_isin_map(http: RateLimitedClient) -> dict[str, str]:
    """Load ISIN -> NSE symbol map from NSE EQUITY_L.csv (cached on disk)."""
    global _NSE_ISIN_MAP_CACHE
    if _NSE_ISIN_MAP_CACHE is not None:
        return _NSE_ISIN_MAP_CACHE

    cache_path = Path("data/cache/nse_equity_l.csv")
    csv_text: Optional[str] = None
    if cache_path.exists() and cache_path.stat().st_size > 1000:
        csv_text = cache_path.read_text(encoding="utf-8", errors="ignore")
    else:
        try:
            resp = http.get(_NSE_EQUITY_CSV_URL, headers={"User-Agent": BSE_HEADERS["User-Agent"]})
            if resp.status_code < 400 and resp.text and "ISIN NUMBER" in resp.text:
                csv_text = resp.text
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(csv_text, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            log.debug("NSE EQUITY_L.csv fetch failed: %s", exc)

    mapping: dict[str, str] = {}
    if csv_text:
        import csv

        for row in csv.DictReader(csv_text.splitlines()):
            clean_row = {str(k).strip(): v for k, v in row.items() if k is not None}
            isin = (clean_row.get("ISIN NUMBER") or "").strip().upper()
            sym = (clean_row.get("SYMBOL") or "").strip().upper()
            if isin and sym:
                mapping[isin] = sym
    _NSE_ISIN_MAP_CACHE = mapping
    return mapping


def _discover_from_nse(
    http: RateLimitedClient,
    record: IpoInputRecord,
) -> list[AnchorDocumentCandidate]:
    """Discover Anchor Allocation ZIP/PDF from NSE issue-information API."""
    sym = (record.exchange_symbol or "").strip().upper()
    if not sym or sym.isdigit():
        isin = (record.isin or "").strip().upper()
        sym = _load_nse_isin_map(http).get(isin, "") if isin else ""
    if not sym or sym.isdigit():
        return []

    if id(http) not in _NSE_WARMED_CLIENTS:
        http.warm_session(_NSE_HOME, headers={"User-Agent": BSE_HEADERS["User-Agent"]})
        _NSE_WARMED_CLIENTS.add(id(http))

    for series in ("SME", "Equity"):
        page_url = f"https://www.nseindia.in/market-data/issue-information?symbol={sym}&series={series}&type=Past"
        try:
            resp = http.get(
                _NSE_IPO_DETAIL_API,
                params={"symbol": sym, "series": series, "type": "Past"},
                headers={
                    "User-Agent": BSE_HEADERS["User-Agent"],
                    "Accept": "application/json,*/*",
                    "Referer": page_url,
                },
            )
            if resp.status_code >= 400 or not resp.text:
                continue
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            log.debug("NSE ipo-detail failed for %s (%s): %s", sym, series, exc)
            continue

        items = (data.get("issueInfo") or {}).get("dataList") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip().lower()
            val = str(item.get("value") or "").strip()
            if "anchor allocation report" in title and val.startswith("http"):
                return [
                    AnchorDocumentCandidate(
                        ipo_id=record.ipo_id,
                        company_name=record.company_name,
                        source="nse_anchor",
                        priority=1,
                        title=f"NSE Anchor Allocation Report ({sym})",
                        url=val,
                        document_date=record.open_date or record.listing_date or record.close_date,
                        page_url=page_url,
                    )
                ]
    return []


def _load_chittorgarh_year_index(http: RateLimitedClient, year: int) -> list[dict[str, str]]:
    """Fetch and cache Chittorgarh report-82 IPO index (Mainboard + SME) for ``year``."""
    if year in _CHITTORGARH_INDEX_CACHE:
        return _CHITTORGARH_INDEX_CACHE[year]

    disk_cache = Path(f"data/cache/chittorgarh/index_{year}.json")
    if disk_cache.exists() and disk_cache.stat().st_size > 10:
        try:
            import json

            entries = json.loads(disk_cache.read_text(encoding="utf-8"))
            if isinstance(entries, list) and entries:
                _CHITTORGARH_INDEX_CACHE[year] = entries
                return entries
        except Exception:  # noqa: BLE001
            pass

    entries: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    fys = (f"{year - 1}-{str(year)[-2:]}", f"{year}-{str(year + 1)[-2:]}")
    for fy in fys:
        for page in range(1, 25):
            url = _CHITTORGARH_REPORT_ALL_API.format(page=page, year=year, fy=fy)
            try:
                resp = http.get(url, headers=_CHITTORGARH_HEADERS)
                if resp.status_code >= 400 or not resp.text:
                    break
                rows = resp.json().get("reportTableData") or []
            except Exception as exc:  # noqa: BLE001
                log.debug("Chittorgarh index fetch failed (%s): %s", url, exc)
                break
            if not rows:
                break
            added = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                comp_html = str(row.get("Company") or "")
                m = re.search(r'href=["\']([^"\']+)["\']', comp_html)
                if not m:
                    continue
                href = m.group(1).strip()
                detail_url = href if href.startswith("http") else f"{_CHITTORGARH_BASE}{href}"
                if detail_url in seen_urls:
                    continue
                seen_urls.add(detail_url)
                added += 1
                comp_name = re.sub(r"<[^>]+>", "", comp_html).strip()
                comp_name = re.sub(r"\s+IPO$", "", comp_name, flags=re.I).strip()
                entries.append(
                    {
                        "url": detail_url,
                        "isin": str(row.get("~isin") or "").strip().upper(),
                        "bse_code": str(row.get("~bse_script_code") or "").strip(),
                        "name_norm": _clean_company_query(comp_name).lower(),
                    }
                )
            if added == 0:
                break

    if entries:
        try:
            import json

            disk_cache.parent.mkdir(parents=True, exist_ok=True)
            disk_cache.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    _CHITTORGARH_INDEX_CACHE[year] = entries
    return entries


def _lookup_chittorgarh_detail_url(http: RateLimitedClient, record: IpoInputRecord) -> Optional[str]:
    """Find Chittorgarh IPO detail URL by ISIN, BSE scrip code, or company name."""
    year = record.issue_year
    if not year and record.open_date and len(record.open_date) >= 4 and record.open_date[:4].isdigit():
        year = int(record.open_date[:4])
    if not year:
        return None

    entries = _load_chittorgarh_year_index(http, year)
    rec_isin = (record.isin or "").strip().upper()
    rec_sym = (record.exchange_symbol or "").strip()
    rec_norm = _clean_company_query(record.company_name).lower()

    if rec_isin:
        for e in entries:
            if e["isin"] and e["isin"] == rec_isin:
                return e["url"]
    if rec_sym and rec_sym.isdigit():
        for e in entries:
            if e["bse_code"] and e["bse_code"] == rec_sym:
                return e["url"]
    if rec_norm:
        for e in entries:
            en = e["name_norm"]
            if en and (en == rec_norm or rec_norm in en or en in rec_norm):
                return e["url"]
    return None


def _discover_from_chittorgarh(
    http: RateLimitedClient,
    record: IpoInputRecord,
) -> list[AnchorDocumentCandidate]:
    """Extract anchor investor PDF URLs from the IPO's Chittorgarh detail page."""
    urls_to_check: list[str] = []
    if record.detail_url and "chittorgarh.com" in record.detail_url.lower():
        urls_to_check.append(record.detail_url)
    for ref in record.source_references or []:
        ref_url = str(ref.get("source_url") or ref.get("url") or "").strip()
        if ref_url and "chittorgarh.com" in ref_url.lower() and ref_url not in urls_to_check:
            urls_to_check.append(ref_url)

    if not urls_to_check:
        found_url = _lookup_chittorgarh_detail_url(http, record)
        if found_url:
            urls_to_check.append(found_url)

    if not urls_to_check:
        return []

    from selectolax.parser import HTMLParser

    out: list[AnchorDocumentCandidate] = []
    seen: set[str] = set()
    for page_url in urls_to_check[:1]:
        try:
            resp = http.get(page_url, headers={"User-Agent": BSE_HEADERS["User-Agent"]})
            if resp.status_code >= 400 or not resp.text:
                continue
            html = resp.text
        except Exception as exc:  # noqa: BLE001
            log.debug("Chittorgarh fallback fetch failed for %s: %s", record.company_name, exc)
            continue

        pdf_candidates: list[tuple[str, str]] = []
        tree = HTMLParser(html)
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if ".pdf" in href.lower():
                pdf_candidates.append((href, (a.text() or "").strip()))

        unescaped = html.replace("\\/", "/")
        for url in re.findall(r'https?://[^\s"\'<>\\]+\.pdf', unescaped, re.IGNORECASE):
            pdf_candidates.append((url, ""))

        for pdf_url, link_text in pdf_candidates:
            low_u = pdf_url.lower()
            low_t = link_text.lower()
            if "anchor" not in low_u and "anchor" not in low_t:
                continue
            if pdf_url in seen:
                continue
            seen.add(pdf_url)
            out.append(
                AnchorDocumentCandidate(
                    ipo_id=record.ipo_id,
                    company_name=record.company_name,
                    source="chittorgarh_anchor",
                    priority=3,
                    title=link_text or "Chittorgarh Anchor Investor PDF",
                    url=pdf_url,
                    page_url=page_url,
                )
            )
    return out
