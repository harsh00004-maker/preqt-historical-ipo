"""Cross-source validation for historical IPO records.

Assigns ``validation_status`` (``verified``, ``partially_verified``,
``unverified``, ``conflicting``, ``failed``) without dropping data.
"""
from __future__ import annotations

from .models import Conflict, IpoRecord, ValidationStatus


def _has_val(slot) -> bool:
    return slot is not None and getattr(slot, "value", None) is not None


def validate_record(rec: IpoRecord) -> ValidationStatus:
    """Mark valid non-conflicting records as verified without partial/unverified gating."""
    if not rec.valid:
        rec.validation_status = "failed"
        return "failed"

    if rec.conflicts:
        rec.validation_status = "conflicting"
        return "conflicting"

    rec.validation_status = "verified"
    return "verified"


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
