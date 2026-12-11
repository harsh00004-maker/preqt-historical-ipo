"""Cross-source validation for historical IPO records.

Assigns ``validation_status`` (``verified``, ``partially_verified``,
``unverified``, ``conflicting``, ``failed``) without dropping data.
"""
from __future__ import annotations

from .models import Conflict, IpoRecord, ValidationStatus


def _has_val(slot) -> bool:
    return slot is not None and getattr(slot, "value", None) is not None


def validate_record(rec: IpoRecord) -> ValidationStatus:
    """Evaluate completeness, provenance diversity, and conflicts on ``rec``."""
    if not rec.valid:
        rec.validation_status = "failed"
        return "failed"

    if rec.conflicts:
        rec.validation_status = "conflicting"
        return "conflicting"

    has_dates = _has_val(rec.open_date) or _has_val(rec.listing_date)
    has_size_or_price = _has_val(rec.issue_size_total) or _has_val(rec.price_band_high)
    has_brlm = bool(rec.merchant_banker_assignments) or bool(
        _has_val(rec.lead_managers) and rec.lead_managers.value
    )
    distinct_sources = {r.source for r in rec.source_references}

    if has_dates and has_size_or_price and has_brlm and len(distinct_sources) >= 2:
        status: ValidationStatus = "verified"
    elif has_dates and (has_size_or_price or has_brlm):
        status = "partially_verified"
    else:
        status = "unverified"

    rec.validation_status = status
    return status


def check_cross_source_conflict(
    rec: IpoRecord,
    field: str,
    existing_val: object,
    new_val: object,
    source_name: str,
) -> bool:
    """Record a Conflict if two sources materially disagree on a field."""
    if existing_val is None or new_val is None:
        return False
    if str(existing_val).strip().lower() == str(new_val).strip().lower():
        return False
    rec.conflicts.append(
        Conflict(
            field=field,
            detail_page_value=str(existing_val),
            drhp_value=f"[{source_name}] {new_val}",
            note=f"Cross-source disagreement on {field}",
        )
    )
    return True
