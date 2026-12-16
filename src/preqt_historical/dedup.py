"""Multi-attribute duplicate detection for historical IPO records.

Never relies on company name alone. Combines:
  - ISIN
  - Exchange symbol + year
  - Source identifier
  - Normalized company name + issue dates + issue size
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .models import IpoRecord

_CORP_NOISE = re.compile(
    r"\b(limited|ltd\.?|private|pvt\.?|ipo|fpo|rhp|drhp|india|industries|enterprises)\b",
    re.IGNORECASE,
)


def normalize_company_key(name: str) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", (name or "").lower())
    s = _CORP_NOISE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


@dataclass(frozen=True)
class DuplicateMatch:
    ipo_id_a: str
    ipo_id_b: str
    score: float
    reasons: list[str]


def _pv(slot) -> Optional[object]:
    return getattr(slot, "value", None) if slot is not None else None


def _issue_size_cr(rec: IpoRecord) -> Optional[float]:
    m = _pv(rec.issue_size_total)
    amt = getattr(m, "amount", None) if m is not None else None
    return (amt / 1e7) if isinstance(amt, (int, float)) else None


def compare_records(a: IpoRecord, b: IpoRecord) -> Optional[DuplicateMatch]:
    """Compare two records using multiple attributes; return DuplicateMatch if >= 0.70."""
    if a.ipo_id == b.ipo_id:
        return None

    reasons: list[str] = []
    score = 0.0

    # 1. Exact ISIN
    if a.isin and b.isin and a.isin.strip().upper() == b.isin.strip().upper():
        score = max(score, 0.98)
        reasons.append(f"exact_isin:{a.isin}")

    # 2. Exact exchange symbol + same year
    if (
        a.exchange_symbol
        and b.exchange_symbol
        and a.exchange_symbol.strip().upper() == b.exchange_symbol.strip().upper()
        and a.issue_year
        and b.issue_year
        and a.issue_year == b.issue_year
    ):
        score = max(score, 0.92)
        reasons.append(f"symbol_year:{a.exchange_symbol}:{a.issue_year}")

    # 3. Shared source_identifier on same source
    a_refs = {(r.source, r.source_identifier) for r in a.source_references if r.source_identifier}
    b_refs = {(r.source, r.source_identifier) for r in b.source_references if r.source_identifier}
    shared = a_refs & b_refs
    if shared:
        score = max(score, 0.99)
        reasons.append(f"shared_source_id:{sorted(shared)[0]}")

    # 4. Normalized company name + date or size corroboration
    name_a = normalize_company_key(a.company_name)
    name_b = normalize_company_key(b.company_name)
    if name_a and name_a == name_b:
        open_a, open_b = _pv(a.open_date), _pv(b.open_date)
        list_a, list_b = _pv(a.listing_date), _pv(b.listing_date)
        size_a, size_b = _issue_size_cr(a), _issue_size_cr(b)

        if open_a and open_b and open_a == open_b:
            score = max(score, 0.90)
            reasons.append(f"name+open_date:{open_a}")
        elif list_a and list_b and list_a == list_b:
            score = max(score, 0.88)
            reasons.append(f"name+listing_date:{list_a}")
        elif a.issue_year and b.issue_year and a.issue_year == b.issue_year:
            if size_a and size_b and abs(size_a - size_b) / max(size_a, size_b) <= 0.05:
                score = max(score, 0.82)
                reasons.append(f"name+year+size:{a.issue_year}")
            else:
                score = max(score, 0.72)
                reasons.append(f"name+year:{a.issue_year}")

    if score >= 0.70 and reasons:
        return DuplicateMatch(ipo_id_a=a.ipo_id, ipo_id_b=b.ipo_id, score=score, reasons=reasons)
    return None


def find_duplicates(records: list[IpoRecord]) -> list[DuplicateMatch]:
    """Find all duplicate candidates across a list of records."""
    matches: list[DuplicateMatch] = []
    n = len(records)
    for i in range(n):
        for j in range(i + 1, n):
            m = compare_records(records[i], records[j])
            if m is not None:
                matches.append(m)
    return matches
