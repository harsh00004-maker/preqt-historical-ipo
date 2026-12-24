"""Automated validation for extracted Anchor Investor tables."""
from __future__ import annotations

from dataclasses import dataclass, field
import re

from .detector import AnchorDocumentAnalysis
from .extractor import TableExtractionResult
from .models import AnchorIpoSummary, ValidationOutcome


@dataclass
class AnchorValidationResult:
    status: ValidationOutcome
    reasons: list[str] = field(default_factory=list)


def validate_anchor_extraction(
    summary: AnchorIpoSummary,
    analysis: AnchorDocumentAnalysis,
    extraction: TableExtractionResult,
) -> AnchorValidationResult:
    """Run all 6 Step-7 validation checks; never silently pass bad data."""
    reasons: list[str] = []
    investors = extraction.investors

    # Check 6: Anchor table found / final allocation doc, but no rows extracted
    if not investors:
        if analysis.is_final_allocation_doc or extraction.table_found:
            reasons.append("Anchor allocation table detected but 0 investor rows extracted")
            return AnchorValidationResult(status="review_required", reasons=reasons)
        return AnchorValidationResult(status="no_anchor_data", reasons=["No final Anchor allocation table found"])

    # Check 1: Mandatory fields & shares_allocated * allocation_price ≈ allocation_amount
    missing_mandatory: list[str] = []
    bad_names: list[str] = []
    mismatch_rows: list[str] = []
    for idx, inv in enumerate(investors, start=1):
        sh = inv.shares_allocated
        px = inv.allocation_price
        amt = inv.allocation_amount
        nm = (inv.investor_name or "").strip()
        if (
            not nm
            or sh is None
            or px is None
            or amt is None
            or not inv.source_url
            or not inv.document_date
        ):
            missing_mandatory.append(f"row {inv.sr_no or idx}")
        elif re.fullmatch(r"[\d,.\s]+", nm) or nm.lower() in {"fund", "limited", "ltd", "india", "trust", "capital"}:
            bad_names.append(f"row {inv.sr_no or idx} ({nm})")
        if sh is not None and px is not None and amt is not None and amt > 0:
            expected = sh * px
            tol = max(5.0, expected * 0.005)
            if abs(expected - amt) > tol:
                mismatch_rows.append(
                    f"row {inv.sr_no or idx} ({inv.normalized_investor_name[:30]}): "
                    f"{sh}*{px}={expected:.2f} != {amt:.2f}"
                )
    if missing_mandatory:
        reasons.append(
            f"Missing mandatory field(s) on {len(missing_mandatory)} row(s): "
            + ", ".join(missing_mandatory[:5])
        )
    if bad_names:
        reasons.append(
            f"Invalid/truncated investor name(s) on {len(bad_names)} row(s): "
            + ", ".join(bad_names[:5])
        )
    if mismatch_rows:
        reasons.append(
            f"shares*price != amount on {len(mismatch_rows)} row(s): " + "; ".join(mismatch_rows[:3])
        )

    # Check 2: Sum of investor shares matches reported total_anchor_shares
    shares_vals = [inv.shares_allocated for inv in investors if inv.shares_allocated is not None]
    if len(shares_vals) != len(investors):
        reasons.append(
            f"Missing shares_allocated on {len(investors) - len(shares_vals)}/{len(investors)} row(s)"
        )
    elif summary.total_anchor_shares is not None and summary.total_anchor_shares > 0:
        sum_shares = sum(shares_vals)
        tol = max(5.0, summary.total_anchor_shares * 0.005)
        if abs(sum_shares - summary.total_anchor_shares) > tol:
            reasons.append(
                f"Sum of shares ({sum_shares:,.0f}) != reported total_anchor_shares ({summary.total_anchor_shares:,.0f})"
            )

    # Check 3: Extracted investor count matches reported_investor_count (when available)
    if summary.reported_investor_count is not None and summary.reported_investor_count > 0:
        if len(investors) != summary.reported_investor_count:
            reasons.append(
                f"Extracted investor count ({len(investors)}) != reported_investor_count ({summary.reported_investor_count})"
            )

    # Check 4: Duplicate investor records for the same IPO
    seen_sr: set[int] = set()
    dup_sr: list[int] = []
    seen_rows: set[tuple[str, float, float]] = set()
    dup_names: list[str] = []
    for inv in investors:
        if inv.sr_no is not None:
            if inv.sr_no in seen_sr:
                dup_sr.append(inv.sr_no)
            seen_sr.add(inv.sr_no)
        key = (
            inv.normalized_investor_name.lower(),
            inv.shares_allocated or -1.0,
            inv.allocation_amount or -1.0,
        )
        if key in seen_rows:
            dup_names.append(inv.normalized_investor_name)
        seen_rows.add(key)
    if dup_sr:
        reasons.append(f"Duplicate Sr. No. detected: {dup_sr[:5]}")
    shares_match_total = (
        len(shares_vals) == len(investors)
        and summary.total_anchor_shares is not None
        and summary.total_anchor_shares > 0
        and abs(sum(shares_vals) - summary.total_anchor_shares)
        <= max(5.0, summary.total_anchor_shares * 0.005)
    )
    if dup_names and (dup_sr or not shares_match_total):
        reasons.append(f"Duplicate investor record(s) detected: {dup_names[:3]}")

    # Check 5: Incomplete or truncated multi-page tables
    sr_nos = [inv.sr_no for inv in investors if inv.sr_no is not None]
    if sr_nos:
        expected_seq = list(range(1, len(investors) + 1))
        if len(sr_nos) == len(investors) and sr_nos != expected_seq:
            missing = sorted(set(range(1, max(sr_nos) + 1)) - set(sr_nos))
            if missing:
                reasons.append(f"Missing Sr. No. sequence (possible truncated table): {missing[:10]}")
    if not extraction.found_total_row and summary.total_anchor_shares is None:
        reasons.append("No TOTAL row or reported total_anchor_shares found to verify completeness")

    if reasons:
        return AnchorValidationResult(status="review_required", reasons=reasons)
    return AnchorValidationResult(status="pass", reasons=[])
