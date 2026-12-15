"""Map a canonical :class:`IpoRecord` to Preqt Create-Deal Step 2/3/4/5 payloads."""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Optional

_CR_IN_RUPEES = 1e7
_YEAR_RE = re.compile(r"(\d{4})")


def _status_value(value: Any) -> dict:
    return {"status": value is not None and value != "", "data": value}


def _to_iso_datetime(date_str: Optional[str]) -> Optional[str]:
    if not date_str:
        return None
    try:
        return datetime.fromisoformat(date_str).strftime("%Y-%m-%dT00:00:00.000Z")
    except ValueError:
        return None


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


def _pv(prov: Any) -> Any:
    if prov is None:
        return None
    return getattr(prov, "value", None)


def _llm(extras: dict, key: str) -> Any:
    raw = (extras or {}).get(f"llm_{key}")
    if not raw:
        return None
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None


def build_step2_payload_from_record(
    rec,
    deal_id: str,
    *,
    rhp_deck_files: Optional[list[dict]] = None,
    pitch_deck_files: Optional[list[dict]] = None,
) -> dict:
    rhp_deck_files = rhp_deck_files or []
    pitch_deck_files = pitch_deck_files or []
    extras = getattr(rec, "extras", None) or {}

    board_llm = _llm(extras, "board_of_directors") or _llm(extras, "board") or []
    board_data = [
        {
            "name": m.get("name", ""),
            "designation": m.get("designation", ""),
            "background": m.get("bio") or m.get("background", ""),
            "profile_image": [],
            "linkedin_url": "",
        }
        for m in board_llm
        if isinstance(m, dict) and m.get("name")
    ]

    about = (_pv(getattr(rec, "company_about", None)) or "").strip()

    objs = _pv(getattr(rec, "objects_of_issue", None)) or []
    line_items = [
        (getattr(o, "purpose", "") or "", getattr(o, "amount", None))
        for o in objs
        if not re.match(r"\s*(grand\s+)?total\b", getattr(o, "purpose", "") or "", re.IGNORECASE)
    ]
    known_sum = sum(a for _, a in line_items if isinstance(a, (int, float)))
    issue_total = _pv(getattr(rec, "issue_size_total", None))
    gross_rupees = getattr(issue_total, "amount", None) if issue_total is not None else None
    denom = gross_rupees if isinstance(gross_rupees, (int, float)) and gross_rupees >= known_sum else known_sum
    residual = (denom - known_sum) if denom else 0
    uof_data = []
    for purpose, amt in line_items:
        if not isinstance(amt, (int, float)) and residual > 0:
            amt, residual = residual, 0
        amt_cr = round(amt / _CR_IN_RUPEES, 2) if isinstance(amt, (int, float)) else None
        pct = round(amt / denom * 100, 2) if isinstance(amt, (int, float)) and denom else None
        uof_data.append({"label_name": purpose, "description": "", "amount_in_cr": amt_cr, "amount_in_percent": pct})
    total_cr = round(denom / _CR_IN_RUPEES, 2) if denom else None

    open_iso = _to_iso_datetime(_pv(getattr(rec, "open_date", None)))
    close_iso = _to_iso_datetime(_pv(getattr(rec, "close_date", None)))

    overview: dict = {
        "status": True,
        "about": {"status": bool(about), "data": about},
        "ipo_timeline": {
            "status": open_iso is not None and close_iso is not None,
            "data": {
                "ipo_open_date": open_iso,
                "ipo_close_date": close_iso,
                "tentative_allotment": _to_iso_datetime(_pv(getattr(rec, "allotment_date", None))),
                "initiation_of_refunds": _to_iso_datetime(_pv(getattr(rec, "refund_date", None))),
                "credit_of_shares_to_demat": _to_iso_datetime(_pv(getattr(rec, "credit_date", None))),
                "tentative_listing_date": _to_iso_datetime(_pv(getattr(rec, "listing_date", None))),
            },
        },
        "utilisation_of_funds": {"status": bool(uof_data), "label_name": "Fund Allocation", "data": uof_data},
        "utilisation_of_funds_total_in_cr": {"status": total_cr is not None, "data": total_cr},
        "rhp_deck": {"label_name": "RHP Deck", "status": bool(rhp_deck_files), "file": rhp_deck_files},
        "pitch_deck": {"label_name": "Pitch Deck", "status": bool(pitch_deck_files), "file": pitch_deck_files},
        "company_intro_videos": {"status": False, "data": []},
        "board_of_directors": {"status": bool(board_data), "data": board_data},
        "company_gallery": {"status": False, "data": []},
        "peer_comparison": {"status": False, "label_name": "Peer Comparison", "data": []},
    }
    return {"id": deal_id, "overview": overview}


def build_step3_payload_from_record(rec, deal_id: str) -> dict:
    biz = _llm(getattr(rec, "extras", None) or {}, "business") or {}
    business_model_text = biz.get("business_model") or _pv(getattr(rec, "company_about", None)) or ""
    sales_channel_text = biz.get("sales_channel") or ""
    products = [
        {"name": p.get("name", p) if isinstance(p, dict) else str(p), "image": []}
        for p in (biz.get("products") or [])
        if p
    ]
    services = [
        {"name": s.get("name", s) if isinstance(s, dict) else str(s), "image": []}
        for s in (biz.get("services") or [])
        if s
    ]
    clients = [
        {"name": c.get("name", c) if isinstance(c, dict) else str(c), "logo": []}
        for c in (biz.get("clients") or biz.get("key_clients") or [])
        if c
    ]
    geo = [
        {"label_name": g.get("label_name", ""), "content": g.get("content", "")}
        for g in (biz.get("geographical_presence") or [])
        if isinstance(g, dict) and g.get("content")
    ]

    business: dict = {
        "products": {"status": bool(products), "label_name": "Products", "tool_tip": "Products info", "data": products},
        "services": {"status": bool(services), "label_name": "Services", "tool_tip": "Services info", "data": services},
        "geographical_presence": {"status": bool(geo), "label_name": "Geographical Presence", "data": geo},
        "business_model": {"status": bool(business_model_text), "label_name": "Business Model", "data": business_model_text},
        "sales_channel": {"status": bool(sales_channel_text), "label_name": "Sales Channel", "data": sales_channel_text},
        "clients": {"status": bool(clients), "label_name": "Clients", "data": clients},
    }
    return {"id": deal_id, "business": business}


def _metric_field(metric: str) -> Optional[str]:
    m = (metric or "").strip().lower()
    if not m:
        return None
    if "profit after tax" in m or "net profit" in m or re.search(r"\bpat\b", m):
        return "pat_in_cr"
    if "ebitda" in m:
        return "ebitda_in_cr"
    if "revenue" in m or "total income" in m:
        return "revenue_in_cr"
    return None


def _year_from_period(period: str) -> Optional[int]:
    if not period:
        return None
    match = _YEAR_RE.search(period)
    return int(match.group(1)) if match else None


def _by_metric_year(rec) -> dict[str, dict[int, float]]:
    out: dict[str, dict[int, float]] = {}
    for r in (_pv(getattr(rec, "financials", None)) or []):
        metric = (getattr(r, "metric", "") or "").strip().lower()
        val = getattr(r, "value", None)
        y = _year_from_period(getattr(r, "period", "") or "")
        if metric and y and isinstance(val, (int, float)):
            out.setdefault(metric, {})[y] = float(val)
    return out


def _env(x: Any) -> dict:
    return {"status": x is not None, "data": x}


def _find_metric(bm: dict, *alts: str) -> dict[int, float]:
    for m, vals in bm.items():
        if any(a in m for a in alts):
            return vals
    return {}


def build_step4_payload_from_record(rec, deal_id: str) -> dict:
    extras = getattr(rec, "extras", None) or {}
    bm = _by_metric_year(rec)
    revenue = _find_metric(bm, "revenue", "total income")
    ebitda = _find_metric(bm, "ebitda")
    pat = _find_metric(bm, "profit after tax", "net profit", "pat")
    years = sorted(set(revenue) | set(ebitda) | set(pat))

    pe = _extra_num(extras, "pe_ratio", "pe_pre", "pe_post")
    roe = _extra_num(extras, "roe", "roe_percent")
    roce = _extra_num(extras, "roce", "roce_percent")
    de = _extra_num(extras, "debt_equity", "debt_to_equity")

    perf_rows = []
    if years:
        latest = max(years)
        for y in years:
            rev, prev = revenue.get(y), revenue.get(y - 1)
            growth = round((rev / prev - 1) * 100, 2) if (rev and prev) else None
            last = y == latest
            perf_rows.append(
                {
                    "year": {
                        "status": True,
                        "value": y,
                        "data": {
                            "revenue_in_cr": _env(rev),
                            "topline_growth_percent": _env(growth),
                            "earnings": {"ebitda_in_cr": _env(ebitda.get(y)), "pat_in_cr": _env(pat.get(y))},
                            "valuation": {"pe_ratio": _env(pe if last else None)},
                            "returns_on_capital": {
                                "roa_percent": _env(None),
                                "roe_percent": _env(roe if last else None),
                                "roce_percent": _env(roce if last else None),
                            },
                            "leverage_and_coverage": {"debt_to_equity": _env(de if last else None), "interest_coverage_ratio": _env(None)},
                            "working_capital": {"debtor_days": _env(None), "creditor_days": _env(None), "inventory_days": _env(None), "working_capital_ccc": _env(None)},
                            "asset_efficiency": {"lt_funds_to_fixed_assets": _env(None)},
                            "liquidity": {"current_ratio": _env(None)},
                            "cost_structure": {"cogs_percent_of_revenue": _env(None)},
                        },
                    }
                }
            )

    trend_rows = []
    for y in years:
        rev, ebit, p = revenue.get(y), ebitda.get(y), pat.get(y)
        trend_rows.append(
            {
                "year": y,
                "revenue_in_cr": rev,
                "ebitda_in_cr": ebit,
                "pat_in_cr": p,
                "ebitda_percent": round(ebit / rev * 100, 2) if rev and ebit is not None else None,
                "pat_percent": round(p / rev * 100, 2) if rev and p is not None else None,
                "growth_percent": None,
            }
        )
    trends_data: list[dict] = list(trend_rows) + [{"observation_and_insights": {"status": False, "data": ""}}]

    nw_by = _find_metric(bm, "net worth")
    borrow_by = _find_metric(bm, "borrowing")
    ratio_years = sorted(set(nw_by) | set(borrow_by) | set(pat))
    latest_ratio_year = max(ratio_years) if ratio_years else None
    ratio_data: list[dict] = []
    for y in ratio_years:
        nw_y = nw_by.get(y)
        de_y = round(borrow_by[y] / nw_y, 2) if (y in borrow_by and nw_y) else None
        roe_y = round(pat[y] / nw_y * 100, 2) if (y in pat and nw_y) else None
        roce_y = None
        if y == latest_ratio_year:
            if roe is not None:
                roe_y = roe
            if de is not None:
                de_y = de
            roce_y = roce
        ratio_data.append(
            {
                "year": y,
                "roe_percent": roe_y,
                "debt_to_equity": de_y,
                "roce_percent": roce_y,
                "roa_percent": None,
                "interest_coverage_ratio": None,
                "current_ratio": None,
            }
        )
    any_ratio = bool(ratio_data)
    ratio_data.append({"observation_and_insights": {"status": False, "data": ""}})

    bs_data = []
    for name, label, alts in (
        ("net_worth_in_cr", "Net Worth", ("net worth",)),
        ("total_assets_in_cr", "Total Assets", ("assets",)),
        ("total_borrowing_in_cr", "Total Borrowing", ("borrowing",)),
        ("reserves_in_cr", "Reserves & Surplus", ("reserves",)),
    ):
        vals = _find_metric(bm, *alts)
        if vals:
            totals = [
                {"year": y, "value": vals[y], "direction": "positive" if vals[y] >= 0 else "negative"}
                for y in sorted(vals)
            ]
            bs_data.append({"metric_name": name, "metric_label": label, "tooltip_allowed": False, "tooltip_content": "", "data": [{"total": totals}]})

    return {
        "id": deal_id,
        "financial_highlights": {
            "status": True,
            "financial_trends": {"status": bool(trend_rows), "data": trends_data},
            "financial_ratio": {"status": any_ratio, "data": ratio_data},
            "financial_performance": {"status": bool(perf_rows), "data": perf_rows, "observation_and_insights": {"status": False, "data": ""}},
            "cash_flow_analysis": {"status": False, "data": [], "observation_and_insights": {"status": False, "data": ""}},
            "balance_sheet": {"status": bool(bs_data), "data": bs_data or [{"observation_and_insights": {"status": False, "data": ""}}]},
        },
    }


def build_step5_payload_from_record(rec, deal_id: str) -> dict:
    extras = getattr(rec, "extras", None) or {}
    ind = _llm(extras, "industry") or {}
    drivers = [
        {"label_name": d.get("label_name", ""), "description": d.get("description", "")}
        for d in (ind.get("industry_drivers") or [])
        if isinstance(d, dict) and d.get("description")
    ][:4]
    gov = ind.get("government_policy_support") or ""
    peers = [
        {
            "company_name": p.get("company_name", ""),
            "company_logo": [],
            "revenue_in_cr": p.get("revenue_in_cr"),
            "net_profit_in_cr": p.get("net_profit_in_cr"),
            "ebitda_margin_percent": p.get("ebitda_margin_percent"),
            "roe_percent": p.get("roe_percent"),
            "roce_percent": p.get("roce_percent"),
            "pe_ratio": p.get("pe_ratio"),
        }
        for p in (_llm(extras, "peers") or [])
        if isinstance(p, dict) and p.get("company_name")
    ]

    return {
        "id": deal_id,
        "industry_overview": {
            "status": True,
            "industry_drivers": {"label_name": "Industry Drivers", "status": bool(drivers), "data": drivers},
            "government_policy_support": {"status": bool(gov), "label_name": "Government Policy Support", "data": gov},
            "peer_comparison": {"status": bool(peers), "label_name": "Peer Comparison", "data": peers},
        },
    }
