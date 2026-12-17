"""Non-destructive merge of PDF-extracted fields into an ``IpoRecord``."""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from ..models import Conflict, IpoRecord, Provenanced, SourceName
from .extract import Extracted

log = logging.getLogger(__name__)


def _normalize_source(doc_type: str) -> SourceName:
    dt = (doc_type or "sebi").lower()
    if dt in ("rhp", "drhp", "sebi", "bse"):
        return dt  # type: ignore[return-value]
    if "rhp" in dt and "drhp" not in dt:
        return "rhp"
    if "drhp" in dt:
        return "drhp"
    return "sebi"


def _is_empty_value(val: Any) -> bool:
    return val is None or val == [] or val == ""


def _values_differ(existing: Any, candidate: Any) -> bool:
    if existing == candidate:
        return False
    if isinstance(existing, list) and isinstance(candidate, list):
        return {str(x).strip() for x in existing} != {str(x).strip() for x in candidate}
    return str(existing).strip() != str(candidate).strip()


_CR_IN_RUPEES = 1e7


def _set_cr_extra(extras: dict[str, str], key: str, cr_val: float) -> None:
    """Set a ``*_in_cr`` extra, overwriting prior Rupee-scale (>50,000) values."""
    existing = extras.get(key)
    if existing is not None:
        try:
            if abs(float(existing)) <= 50_000:
                return
        except ValueError:
            pass
    extras[key] = str(round(cr_val, 2))


def _is_bare_year_row(row: object) -> bool:
    raw = (getattr(row, "raw", None) or "").strip()
    return bool(re.fullmatch(r"20[1-3]\d", raw))


def _derive_financial_extras(rec: IpoRecord) -> None:
    """Populate Step-1/Step-4 scalar extras (in Crores) from ``rec.financials``."""
    fin = [
        r for r in ((rec.financials.value if rec.financials else None) or [])
        if not _is_bare_year_row(r)
    ]
    if rec.financials and rec.financials.value is not None and len(fin) != len(rec.financials.value):
        rec.financials.value = fin or None
    if fin:
        latest_by_metric: dict[str, tuple[int, float]] = {}
        for row in fin:
            metric = (row.metric or "").lower()
            m_yr = re.search(r"(\d{4})", row.period or "")
            yr = int(m_yr.group(1)) if m_yr else 0
            if row.value is None:
                continue
            for key, terms in (
                ("revenue_in_cr", ("revenue", "total income")),
                ("pat_in_cr", ("pat", "profit after tax", "net profit")),
                ("ebitda_in_cr", ("ebitda",)),
                ("net_worth_in_cr", ("net worth", "networth")),
            ):
                if any(t in metric for t in terms):
                    prev = latest_by_metric.get(key)
                    if prev is None or yr >= prev[0]:
                        latest_by_metric[key] = (yr, float(row.value))

        for key, (_, val_rupees) in latest_by_metric.items():
            _set_cr_extra(rec.extras, key, val_rupees / _CR_IN_RUPEES)

        rev = latest_by_metric.get("revenue_in_cr", (0, 0.0))[1]
        pat = latest_by_metric.get("pat_in_cr", (0, 0.0))[1]
        nw = latest_by_metric.get("net_worth_in_cr", (0, 0.0))[1]
        if rev > 0 and pat != 0:
            rec.extras.setdefault("pat_margin", str(round((pat / rev) * 100.0, 2)))
        if nw > 0 and pat != 0:
            rec.extras.setdefault("roe", str(round((pat / nw) * 100.0, 2)))

    fresh = rec.fresh_issue_size.value if rec.fresh_issue_size else None
    ofs = rec.offer_for_sale_size.value if rec.offer_for_sale_size else None
    if (rec.issue_size_total is None or rec.issue_size_total.value is None) and (fresh or ofs):
        total_amt = (fresh.amount or 0.0 if fresh else 0.0) + (ofs.amount or 0.0 if ofs else 0.0)
        if total_amt > 0:
            from ..models import Money, Provenanced
            rec.issue_size_total = Provenanced(
                value=Money(amount=total_amt, raw=f"₹{total_amt / _CR_IN_RUPEES:.2f} Cr"),
                source="derived",
                confidence=0.9,
            )
    if fresh and ofs:
        rec.extras.setdefault("sale_type", "fresh_and_ofs")
    elif fresh:
        rec.extras.setdefault("sale_type", "fresh_only")
    elif ofs:
        rec.extras.setdefault("sale_type", "ofs_only")


def merge_into_record(
    rec: IpoRecord,
    extracted: dict[str, Extracted],
    doc_type: str = "PDF",
    *,
    extras: Optional[dict[str, str]] = None,
) -> tuple[int, int]:
    """Merge ``extracted`` fields into ``rec`` without overwriting existing values.

    Returns ``(filled_count, conflict_count)``.
    """
    source = _normalize_source(doc_type)
    filled = 0
    conflicted = 0

    for field, ex in extracted.items():
        if not hasattr(rec, field):
            continue
        new_value = ex.value
        if _is_empty_value(new_value):
            continue

        current = getattr(rec, field, None)
        if isinstance(current, Provenanced):
            existing_value = current.value
            if _is_empty_value(existing_value):
                setattr(
                    rec,
                    field,
                    Provenanced.from_pdf(
                        new_value,
                        source=source,
                        source_page=ex.page,
                        confidence=ex.confidence,
                    ),
                )
                filled += 1
            elif _values_differ(existing_value, new_value):
                rec.conflicts.append(
                    Conflict(
                        field=field,
                        detail_page_value=str(existing_value),
                        drhp_value=str(new_value),
                        note=f"source={source} page={ex.page}",
                    )
                )
                conflicted += 1
        elif _is_empty_value(current):
            setattr(rec, field, new_value)
            filled += 1

    if extras:
        for k, v in extras.items():
            if v is not None and v != "":
                rec.extras.setdefault(k, v)

    _sync_merchant_banker_extras(rec)
    _derive_financial_extras(rec)

    if hasattr(rec, "recompute_still_missing"):
        rec.recompute_still_missing()
    return filled, conflicted


def _sync_merchant_banker_extras(rec: IpoRecord) -> None:
    """Propagate PDF-extracted SEBI reg & website to single-banker assignments."""
    if len(rec.merchant_banker_assignments) != 1:
        return
    mb = rec.merchant_banker_assignments[0]
    reg = rec.extras.get("merchant_banker_sebi_reg")
    web = rec.extras.get("merchant_banker_website")
    if reg and not mb.sebi_registration_no:
        mb.sebi_registration_no = reg
    if web and not mb.website:
        mb.website = web
