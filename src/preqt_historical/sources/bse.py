"""BSE historical Public Issues / IPO collector."""
from __future__ import annotations

import json
import logging
from typing import Any, Optional
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

from ..http import RateLimitedClient
from ..models import BoardType, IpoStatus
from .base import HistoricalIssueCandidate, parse_float, parse_iso_date
from .sebi_pdf import SebiPdfMetadata, fetch_and_parse_sebi_pdf

log = logging.getLogger(__name__)

_BSE_HOME = "https://www.bseindia.com/markets/PublicIssues/IPOIssues_new"
_BSE_PUBLIC_ISSUE_API = "https://api.bseindia.com/BseIndiaAPI/api/GetPublicIssue_par_updated/w"
_BSE_ARCHIVE_API = "https://api.bseindia.com/BseIndiaAPI/api/MoreCompanyN/w"
_BSE_LANDING_NG_API = "https://api.bseindia.com/BseIndiaAPI/api/HomePage_Issues_BBS_Landing_ng/w"
_BSE_ISSUE_DETAIL_API = "https://api.bseindia.com/BseIndiaAPI/api/GetMkt_ISSUE_BBS_IPO/w"
_BSE_IPO_DETAILS_NG_API = "https://api.bseindia.com/BseIndiaAPI/api/ipo_details_ng/w"
_BSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bseindia.com/",
    "Origin": "https://www.bseindia.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


_ALLOWED_BSE_IR_FLAGS = frozenset({"IPO", "FPO"})


def _parse_bse_item(item: dict[str, Any], year: int) -> Optional[HistoricalIssueCandidate]:
    ir_flag = str(item.get("IR_flag") or "").strip().upper()
    if ir_flag and ir_flag not in _ALLOWED_BSE_IR_FLAGS:
        return None
    company = (
        item.get("Scrip_Name")
        or item.get("CompanyName")
        or item.get("CompName")
        or ""
    ).strip()
    if not company:
        return None
    open_dt = parse_iso_date(item.get("Start_Dt") or item.get("OpenDate") or item.get("StartDate"))
    close_dt = parse_iso_date(item.get("End_Dt") or item.get("CloseDate") or item.get("EndDate"))
    list_dt = parse_iso_date(item.get("ListedOn") or item.get("ListingDate") or item.get("List_Dt"))
    ref_dt = open_dt or list_dt or close_dt
    if not ref_dt or not ref_dt.startswith(str(year)):
        return None

    platform = str(
        item.get("eXCHANGE_PLATFORM")
        or item.get("IR_FLAG_FULL")
        or item.get("IR_flag")
        or item.get("Platform")
        or item.get("Segment")
        or ""
    ).upper()
    board = BoardType.SME if "SME" in platform else BoardType.MAINBOARD
    scrip_cd = str(
        item.get("Scrip_cd") or item.get("ScripCd") or item.get("ScripCode") or ""
    ).strip() or None
    if not scrip_cd and isinstance(item.get("IMAGE"), str):
        # e.g. https://www.bseindia.com/stock-share-price/vikran-engineering-ltd/vikran/544496/
        parts = [p for p in item["IMAGE"].strip("/").split("/") if p]
        if parts and parts[-1].isdigit():
            scrip_cd = parts[-1]
    isin = str(item.get("ISIN") or "").strip() or None

    p_low = parse_float(item.get("LowerPrice"))
    p_high = parse_float(item.get("UpperPrice"))
    price_band = str(item.get("Price_Band") or "")
    if p_low is None and "-" in price_band:
        parts = price_band.split("-", 1)
        p_low = parse_float(parts[0])
        p_high = parse_float(parts[1])
    elif p_high is None and price_band:
        p_high = parse_float(price_band)

    lms: list[str] = []
    for k in ("LeadManager", "MerchantBanker", "BRLM"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            lms.append(v.strip())

    nav_url = str(item.get("navigate_url") or "").strip()
    source_url = nav_url if nav_url.startswith("http") else _BSE_HOME
    ipo_no = _extract_ipo_no(item, source_url)
    if ipo_no and "IPONo=" not in source_url:
        source_url = f"https://www.bseindia.com/markets/publicissues/displayipo?IPONo={ipo_no}"

    ident = scrip_cd or isin or (item.get("Company_Short_Name") or company).lower().replace(" ", "-")
    return HistoricalIssueCandidate(
        company_name=company,
        year=year,
        source="bse",
        source_identifier=ident,
        source_url=source_url,
        board_type=board,
        status=IpoStatus.LISTED if list_dt else IpoStatus.CLOSED,
        open_date=open_dt,
        close_date=close_dt,
        listing_date=list_dt,
        issue_size_cr=parse_float(item.get("IssueSize")),
        price_band_low=p_low,
        price_band_high=p_high,
        issue_price_final=parse_float(item.get("IssuePrice")),
        listing_day_close=parse_float(item.get("ListingDayClose")),
        listing_gain_pct=parse_float(item.get("ListingDayGain")),
        face_value=parse_float(item.get("Face_Val")),
        isin=isin,
        exchange_symbol=scrip_cd or item.get("Company_Short_Name"),
        listed_at=["BSE_SME"] if board == BoardType.SME else ["BSE"],
        lead_managers=lms,
        raw_payload=json.dumps(item, ensure_ascii=False),
        raw_ext="json",
    )


def _apply_pdf_meta_to_candidate(cand: HistoricalIssueCandidate, pdf_meta: SebiPdfMetadata) -> None:
    """Fill any missing candidate fields from extracted prospectus PDF metadata."""
    if not cand.lead_managers and pdf_meta.lead_managers:
        cand.lead_managers = pdf_meta.lead_managers
    if not cand.registrar and pdf_meta.registrar:
        cand.registrar = pdf_meta.registrar
    if not cand.market_maker and pdf_meta.market_maker:
        cand.market_maker = pdf_meta.market_maker
    if not cand.listed_at and pdf_meta.listed_at:
        cand.listed_at = list(pdf_meta.listed_at)
    if cand.issue_type is None:
        cand.issue_type = pdf_meta.issue_type
    if cand.open_date is None:
        cand.open_date = pdf_meta.open_date
    if cand.close_date is None:
        cand.close_date = pdf_meta.close_date
    if cand.allotment_date is None:
        cand.allotment_date = pdf_meta.allotment_date
    if cand.refund_date is None:
        cand.refund_date = pdf_meta.refund_date
    if cand.credit_date is None:
        cand.credit_date = pdf_meta.credit_date
    if cand.listing_date is None:
        cand.listing_date = pdf_meta.listing_date
    if cand.price_band_low is None:
        cand.price_band_low = pdf_meta.price_band_low
    if cand.price_band_high is None:
        cand.price_band_high = pdf_meta.price_band_high
    if cand.issue_price_final is None:
        cand.issue_price_final = pdf_meta.issue_price_final
    if cand.face_value is None:
        cand.face_value = pdf_meta.face_value
    if cand.lot_size is None:
        cand.lot_size = pdf_meta.lot_size
    if cand.issue_size_cr is None:
        cand.issue_size_cr = pdf_meta.issue_size_cr
    if cand.fresh_issue_size_cr is None:
        cand.fresh_issue_size_cr = pdf_meta.fresh_issue_size_cr
    if cand.offer_for_sale_size_cr is None:
        cand.offer_for_sale_size_cr = pdf_meta.offer_for_sale_size_cr
    if cand.qib_reservation is None:
        cand.qib_reservation = pdf_meta.qib_reservation
    if cand.nii_reservation is None:
        cand.nii_reservation = pdf_meta.nii_reservation
    if cand.retail_reservation is None:
        cand.retail_reservation = pdf_meta.retail_reservation
    if cand.employee_reservation is None:
        cand.employee_reservation = pdf_meta.employee_reservation
    if cand.incorporation_year is None:
        cand.incorporation_year = pdf_meta.incorporation_year
    if cand.registered_office is None:
        cand.registered_office = pdf_meta.registered_office
    if cand.company_website is None:
        cand.company_website = pdf_meta.company_website
    if cand.company_about is None:
        cand.company_about = pdf_meta.company_about
    if cand.industry is None:
        cand.industry = pdf_meta.industry
    if not cand.promoters and pdf_meta.promoters:
        cand.promoters = pdf_meta.promoters
    if cand.pre_issue_promoter_holding is None:
        cand.pre_issue_promoter_holding = pdf_meta.pre_issue_promoter_holding
    if cand.post_issue_promoter_holding is None:
        cand.post_issue_promoter_holding = pdf_meta.post_issue_promoter_holding
    if not cand.objects_of_issue and pdf_meta.objects_of_issue:
        cand.objects_of_issue = pdf_meta.objects_of_issue
    if not cand.financials and pdf_meta.financials:
        cand.financials = pdf_meta.financials


def _extract_ipo_no(item: dict[str, Any], source_url: str) -> Optional[str]:
    for key in ("IPONo", "IPO_NO", "ipo_no", "IpoNo", "id", "Id"):
        val = item.get(key)
        if val is not None and str(val).strip().isdigit():
            return str(val).strip()
    if "IPONo=" in source_url:
        after = source_url.split("IPONo=", 1)[1].split("&", 1)[0].strip()
        if after.isdigit():
            return after
    return None


def _collect_dicts(obj: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(obj, dict):
        out.append(obj)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _collect_dicts(v, out)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _collect_dicts(item, out)


def _parse_bse_lead_managers(raw: str) -> list[str]:
    """Parse BSE lead-manager strings.

    BSE encodes multiple BRLMs separated by ``#``, with each entry formatted as
    ``<Banker Name>^<Address, Pincode, Phone, Email, Contact>``.
    """
    if "^" in raw or "#" in raw:
        out: list[str] = []
        for block in raw.split("#"):
            name = block.split("^", 1)[0].strip()
            if name and name not in out:
                out.append(name)
        return out
    out = []
    for part in raw.replace(";", ",").split(","):
        name = part.strip()
        if name and name not in out:
            out.append(name)
    return out


def _enrich_bse_from_ipo_apis(http: RateLimitedClient, cand: HistoricalIssueCandidate, ipo_no: str) -> None:
    """Fetch BSE GetMkt_ISSUE_BBS_IPO + ipo_details_ng JSON for Lead Managers, Price Band, and RHP ZIP/PDF."""
    rows: list[dict[str, Any]] = []
    for url, param_name in ((_BSE_ISSUE_DETAIL_API, "IPO_NO"), (_BSE_IPO_DETAILS_NG_API, "stripono")):
        try:
            resp = http.get(url, params={param_name: ipo_no}, headers=_BSE_HEADERS)
            if resp.status_code >= 400 or not resp.text:
                continue
            _collect_dicts(resp.json(), rows)
        except Exception as exc:  # noqa: BLE001
            log.debug("BSE detail API %s failed for IPO_NO=%s: %s", url, ipo_no, exc)

    doc_urls: list[tuple[str, str]] = []
    for row in rows:
        role_hint = " ".join(
            str(row.get(rk, "")) for rk in row if any(t in rk.lower() for t in ("type", "role", "cat", "desig"))
        ).lower()
        for k, v in row.items():
            if not v or not isinstance(v, str):
                continue
            kl = k.lower()
            vs = v.strip()
            if (
                "lead" in kl
                or "brlm" in kl
                or "merchant" in kl
                or "bookrunning" in kl
                or ("lm" in kl and "url" not in kl)
                or ("name" in kl and any(t in role_hint for t in ("lead", "brlm", "merchant", "book")))
            ) and len(vs) >= 3 and ".pdf" not in vs.lower() and ".zip" not in vs.lower():
                for name in _parse_bse_lead_managers(vs):
                    if name not in cand.lead_managers:
                        cand.lead_managers.append(name)
            elif ".pdf" in vs.lower() or ".zip" in vs.lower():
                has_prospectus = any(t in kl or t in vs.lower() for t in ("prospectus", "rhp", "drhp"))
                if ("gid" in kl or "gip" in kl or "gid" in vs.lower() or "gip" in vs.lower()) and not (
                    has_prospectus or vs.lower().endswith(".zip")
                ):
                    continue
                full = urljoin("https://www.bseindia.com/", vs)
                dt = "RHP" if has_prospectus else "PDF"
                if all(u != full for _, u in doc_urls):
                    doc_urls.append((dt, full))

        if cand.price_band_low is None and cand.price_band_high is None:
            for k in ("PriceBand", "Price_Band", "IssuePriceBand", "FLOOR_PRICE"):
                if row.get(k):
                    pb = str(row[k])
                    if "-" in pb:
                        p1, p2 = pb.split("-", 1)
                        cand.price_band_low = parse_float(p1)
                        cand.price_band_high = parse_float(p2)
                    break

        if cand.lot_size is None and row.get("Market_Lot"):
            lot = parse_float(str(row["Market_Lot"]).replace(",", ""))
            if lot and lot > 0:
                cand.lot_size = int(lot)

        if cand.issue_size_cr is None and row.get("Issue_Size_No_of_shares"):
            shares = parse_float(str(row["Issue_Size_No_of_shares"]).replace(",", ""))
            px = cand.issue_price_final or cand.price_band_high or cand.price_band_low
            if shares and shares > 0 and px and px > 0:
                cand.issue_size_cr = round((shares * px) / 1e7, 2)

    if doc_urls:
        doc_urls.sort(key=lambda d: 0 if d[0] == "RHP" else 1)
        cand.documents.extend(doc_urls)
        pdf_meta: SebiPdfMetadata = fetch_and_parse_sebi_pdf(http, doc_urls[0][1], headers=_BSE_HEADERS)
        _apply_pdf_meta_to_candidate(cand, pdf_meta)


def _enrich_bse_from_detail(http: RateLimitedClient, cand: HistoricalIssueCandidate) -> None:
    """Fetch BSE detail page (when available) and extract PDF + missing fields."""
    ipo_no = _extract_ipo_no({}, cand.source_url or "")
    if ipo_no:
        _enrich_bse_from_ipo_apis(http, cand, ipo_no)
        if any(dt == "RHP" for dt, _ in cand.documents):
            return
    if not cand.source_url or cand.source_url == _BSE_HOME:
        return
    try:
        resp = http.get(cand.source_url, headers=_BSE_HEADERS)
        if resp.status_code >= 400 or not resp.text:
            return
        tree = HTMLParser(resp.text)
        docs: list[tuple[str, str]] = []
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if ".pdf" in href.lower():
                full_url = urljoin(cand.source_url, href)
                txt = (a.text() or "").lower()
                doc_type = "RHP" if ("rhp" in txt or "prospectus" in txt) and "draft" not in txt else "DRHP"
                docs.append((doc_type, full_url))
        docs.sort(key=lambda d: 0 if d[0] == "RHP" else 1)
        if docs:
            cand.documents.extend(docs)
            pdf_meta: SebiPdfMetadata = fetch_and_parse_sebi_pdf(http, docs[0][1])
            _apply_pdf_meta_to_candidate(cand, pdf_meta)
    except Exception as exc:  # noqa: BLE001
        log.debug("BSE detail enrich failed for %s: %s", cand.source_url, exc)


class BseHistoricalCollector:
    name = "bse"

    def discover_year(self, http: RateLimitedClient, year: int) -> list[HistoricalIssueCandidate]:
        candidates: list[HistoricalIssueCandidate] = []
        seen_idents: set[str] = set()
        http.warm_session(_BSE_HOME, headers={"User-Agent": _BSE_HEADERS["User-Agent"]})
        try:
            # 0. Historical Public Issues NG endpoint (returns IPONo -> Lead Managers + RHP ZIP/PDF)
            for params in (
                {"flag": "2", "scrip_Name": "", "Start_DT": f"01/01/{year}", "end_dt": f"31/12/{year}", "IR_FLAG": ""},
                {"flag": "2", "scrip_Name": "", "Start_DT": "", "end_dt": "", "IR_FLAG": ""},
            ):
                ng_resp = http.get(_BSE_LANDING_NG_API, params=params, headers=_BSE_HEADERS)
                if ng_resp.status_code < 400 and ng_resp.text:
                    ng_data = ng_resp.json()
                    ng_rows = ng_data if isinstance(ng_data, list) else ng_data.get("Table", [])
                    matched_this_call = 0
                    for item in ng_rows:
                        if isinstance(item, dict):
                            cand = _parse_bse_item(item, year)
                            if cand is not None and cand.source_identifier not in seen_idents:
                                seen_idents.add(cand.source_identifier)
                                _enrich_bse_from_detail(http, cand)
                                candidates.append(cand)
                                matched_this_call += 1
                    if matched_this_call > 0:
                        break

            # 1. Historical archive endpoint (2017–present; type=2 Mainboard, type=1 All/SME)
            for bse_type in ("2", "1"):
                arch_resp = http.get(
                    _BSE_ARCHIVE_API,
                    params={"Fromdt": str(year), "company": "", "flag": "1", "type": bse_type},
                    headers=_BSE_HEADERS,
                )
                if arch_resp.status_code < 400:
                    arch_data = arch_resp.json()
                    arch_rows = arch_data if isinstance(arch_data, list) else arch_data.get("Table", [])
                    for item in arch_rows:
                        if isinstance(item, dict):
                            cand = _parse_bse_item(item, year)
                            if cand is not None and cand.source_identifier not in seen_idents:
                                seen_idents.add(cand.source_identifier)
                                _enrich_bse_from_detail(http, cand)
                                candidates.append(cand)

            # 2. Active / recent issues endpoint
            resp = http.get(
                _BSE_PUBLIC_ISSUE_API,
                params={"flag": "1"},
                headers=_BSE_HEADERS,
            )
            if resp.status_code >= 400:
                log.warning("BSE API returned %s for year %d", resp.status_code, year)
            else:
                data = resp.json()
                rows = data if isinstance(data, list) else data.get("Table", [])
                for item in rows:
                    if isinstance(item, dict):
                        cand = _parse_bse_item(item, year)
                        if cand is not None and cand.source_identifier not in seen_idents:
                            seen_idents.add(cand.source_identifier)
                            _enrich_bse_from_detail(http, cand)
                            candidates.append(cand)
        except Exception as exc:  # noqa: BLE001
            log.warning("BSE collector failed for year %d: %s", year, exc)
        log.info("BSE discovered %d issues for %d", len(candidates), year)
        return candidates
