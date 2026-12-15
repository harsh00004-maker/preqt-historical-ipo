"""Map a canonical :class:`IpoRecord` to the Preqt Create-Deal Step 1 payload."""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Optional

_CR_IN_RUPEES = 1e7


def _pv(prov: Any) -> Any:
    if prov is None:
        return None
    return getattr(prov, "value", None)


def _status_value(value: Any) -> dict:
    return {"status": value is not None and value != "", "data": value}


def _to_iso_datetime(date_str: Optional[str]) -> Optional[str]:
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str).strftime("%Y-%m-%dT00:00:00.000Z")
    except ValueError:
        return None


def _rupees_to_cr(money: Any) -> Optional[float]:
    if money is None:
        return None
    inner = getattr(money, "value", None)
    if inner is None:
        return None
    amount = getattr(inner, "amount", None)
    if not isinstance(amount, (int, float)):
        return None
    return round(amount / _CR_IN_RUPEES, 2)


def _extra_num(extras: dict, *keys: str) -> Optional[float]:
    if not extras:
        return None
    for key in keys:
        raw = extras.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, (int, float)):
            return float(raw)
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = raw
        if isinstance(parsed, bool):
            continue
        try:
            return float(parsed)
        except (ValueError, TypeError):
            continue
    return None


def _extra_int(extras: dict, *keys: str) -> Optional[int]:
    val = _extra_num(extras, *keys)
    return int(val) if val is not None else None


def _extra_str(extras: dict, key: str) -> Optional[str]:
    if not extras:
        return None
    raw = extras.get(key)
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        return str(raw)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, str) else raw
    except (ValueError, TypeError):
        return raw


def _derived_metrics(rec, extras: dict, price_to: Optional[float]) -> tuple[Optional[float], Optional[float], Optional[float]]:
    fin = _pv(getattr(rec, "financials", None)) or []
    rev_by_year: dict[int, float] = {}
    for r in fin:
        metric = (getattr(r, "metric", "") or "").lower()
        if "revenue" in metric or "total income" in metric:
            m = re.search(r"\d{4}", getattr(r, "period", "") or "")
            val = getattr(r, "value", None)
            if m and isinstance(val, (int, float)) and val > 0:
                rev_by_year[int(m.group())] = float(val)
    cagr = None
    if len(rev_by_year) >= 2:
        yrs = sorted(rev_by_year)
        start, end, n = rev_by_year[yrs[0]], rev_by_year[yrs[-1]], yrs[-1] - yrs[0]
        if start > 0 and n > 0:
            cagr = round(((end / start) ** (1 / n) - 1) * 100, 2)

    post_shares = _extra_num(extras, "share_holding_post_issue")
    valuation_cr = (
        round(post_shares * price_to / _CR_IN_RUPEES, 2)
        if post_shares and price_to
        else None
    )

    nw_cr = _extra_num(extras, "net_worth_in_cr")
    p2b = None
    if nw_cr and post_shares and price_to:
        nav = nw_cr * _CR_IN_RUPEES / post_shares
        if nav > 0:
            p2b = round(price_to / nav, 2)
    return cagr, valuation_cr, p2b


def build_step1_payload_from_record(
    rec,
    *,
    segment: Optional[str] = None,
    company_logo_files: Optional[list[dict]] = None,
    ipo_doc_files: Optional[list[dict]] = None,
    merchant_banker_logo_files: Optional[list[dict]] = None,
) -> dict:
    """Build the Step 1 ``create-deal`` payload from a canonical :class:`IpoRecord`."""
    if not segment:
        bt = getattr(rec, "board_type", None)
        bt_val = bt.value if hasattr(bt, "value") else str(bt or "mainboard")
        segment = bt_val if bt_val in ("mainboard", "sme") else "mainboard"

    company_logo_files = company_logo_files or []
    ipo_doc_files = ipo_doc_files or []
    merchant_banker_logo_files = merchant_banker_logo_files or []
    extras = getattr(rec, "extras", None) or {}

    sale_type = _extra_str(extras, "sale_type")
    tags = [segment.upper()]
    if sale_type:
        tags.append(sale_type)

    offer_from_iso = _to_iso_datetime(_pv(getattr(rec, "open_date", None)))
    offer_to_iso = _to_iso_datetime(_pv(getattr(rec, "close_date", None)))

    issue_overall = _rupees_to_cr(getattr(rec, "issue_size_total", None))
    fresh = _rupees_to_cr(getattr(rec, "fresh_issue_size", None))
    ofs = _rupees_to_cr(getattr(rec, "offer_for_sale_size", None))

    price_from = _pv(getattr(rec, "price_band_low", None))
    price_to = _pv(getattr(rec, "price_band_high", None)) or _pv(getattr(rec, "issue_price_final", None))
    if price_from is None and price_to is not None:
        price_from = price_to
    lot_size = _pv(getattr(rec, "lot_size", None))
    face_value = _pv(getattr(rec, "face_value", None))

    tiers = _pv(getattr(rec, "lot_tiers", None)) or []
    tier_min_amounts = [
        (t.get("min_amount") if isinstance(t, dict) else getattr(t, "min_amount", None))
        for t in tiers
    ]
    valid_mins = [a for a in tier_min_amounts if isinstance(a, (int, float)) and a > 0]
    min_investment_inr = min(valid_mins) if valid_mins else (lot_size * price_to if lot_size and price_to else None)

    lead_managers = _pv(getattr(rec, "lead_managers", None)) or []
    if not lead_managers and getattr(rec, "merchant_banker_assignments", None):
        lead_managers = [m.normalized_name or m.raw_name for m in rec.merchant_banker_assignments if (m.normalized_name or m.raw_name)]
    merchant_banker_name = lead_managers[0] if lead_managers else ""

    revenue = _extra_num(extras, "revenue_in_cr")
    pat = _extra_num(extras, "pat_in_cr")
    ebitda = _extra_num(extras, "ebitda_in_cr")
    pe = _extra_num(extras, "pe_ratio", "pe_pre", "pe_post")
    roe = _extra_num(extras, "roe", "roe_percent")
    roce = _extra_num(extras, "roce", "roce_percent")
    debt_to_equity = _extra_num(extras, "debt_equity", "debt_to_equity")
    pat_margin = _extra_num(extras, "pat_margin", "pat_margin_percent")

    pre_total = _extra_int(extras, "share_holding_pre_issue")
    post_total = _extra_int(extras, "share_holding_post_issue")
    new_issue_shares = (post_total - pre_total) if (pre_total is not None and post_total is not None) else None

    promoter_pre = _pv(getattr(rec, "pre_issue_promoter_holding", None))
    other_pre = round(100 - promoter_pre, 2) if promoter_pre is not None else None

    company_website = _pv(getattr(rec, "company_website", None))
    listing_date_iso = _to_iso_datetime(_pv(getattr(rec, "listing_date", None)))
    cagr, valuation_cr, p2b = _derived_metrics(rec, extras, price_to)

    return {
        "slug": getattr(rec, "slug", ""),
        "is_scraped": True,
        "is_scraped_content": True,
        "company_logo": company_logo_files,
        "preqt_summary": {"status": False, "data": "", "tool_tip": ""},
        "ipo_review_rating": {
            "badge_text": {"status": False, "value": ""},
            "badge_subtext": {"status": False, "value": ""},
            "overall_recommendation": "",
            "recommendation_description": "",
            "review_breakdown": [],
            "weighted_composite_score": None,
        },
        "gmp": {"status": False, "data": None, "label_name": "GMP", "tool_tip": "", "vector_icon": []},
        "estimated_gain_loss": {"status": False, "data": None, "label_name": "Estimated Gain / Loss", "tool_tip": "", "vector_icon": []},
        "expected_valuation": {"status": False, "data": None, "label_name": "Expected Valuation", "tool_tip": "", "vector_icon": []},
        "chat_bot_supported": "false",
        "company_name": getattr(rec, "company_name", ""),
        "company_represntative_name": "",
        "company_represntative_contact_number": _extra_str(extras, "company_phone") or "",
        "company_represntative_contact_email": _extra_str(extras, "company_email") or "",
        "tags": {"status": True, "data": tags},
        "key_highlights": {"status": False, "data": []},
        "tag_line": {"status": False, "data": ""},
        "issue_size": {
            "status": issue_overall is not None,
            "data": {"fresh_issue": fresh, "offer_for_sale": ofs, "overall": issue_overall},
        },
        "issue_price_per_share": {
            "status": price_from is not None,
            "data": {"from": price_from, "to": price_to},
        },
        "lot_size": _status_value(lot_size),
        "min_investment": {
            "status": min_investment_inr is not None,
            "data": {"amount_in_inr": min_investment_inr, "lot_size": lot_size, "per_lots": True},
        },
        "merchant_banker": {
            "status": bool(merchant_banker_name),
            "data": {"banker_name": merchant_banker_name or "", "logo": merchant_banker_logo_files},
        },
        "offer_date": {
            "status": offer_from_iso is not None,
            "data": {"from": offer_from_iso, "to": offer_to_iso},
        },
        "valuation_in_cr": _status_value(valuation_cr),
        "revenue_fy25_in_cr": _status_value(revenue),
        "pat_fy25_in_cr": _status_value(pat),
        "face_value": _status_value(face_value),
        "offer_price": _status_value(price_to),
        "sale_type": _status_value(sale_type),
        "pat_margin_percent": _status_value(pat_margin),
        "pe_multiple": _status_value(pe),
        "ebitda_fy25_in_cr": _status_value(ebitda),
        "cagr_growth_3y_percent": _status_value(cagr),
        "roe_fy25_percent": _status_value(roe),
        "roce_fy25_percent": _status_value(roce),
        "price_to_book_ratio": _status_value(p2b),
        "debt_to_equity_fy25": _status_value(debt_to_equity),
        "company_website": _status_value(company_website),
        "ipo_doc": {"label_name": "RHP / Anchor Document", "status": bool(ipo_doc_files), "file": ipo_doc_files},
        "listing_date": _status_value(listing_date_iso),
        "share_allocation": {
            "status": pre_total is not None and post_total is not None,
            "data": {
                "pre_issue_shareholding": {"promoters_percent": promoter_pre, "other_percent": other_pre},
                "post_issue_shareholding": {
                    "outstanding_shares_pre_issue": pre_total,
                    "new_issue_shares": new_issue_shares,
                    "total_shares_post_issue": post_total,
                },
            },
        },
        "features": {"status": False, "data": []},
    }
