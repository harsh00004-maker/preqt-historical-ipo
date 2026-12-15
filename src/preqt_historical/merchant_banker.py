"""Merchant Banker / BRLM normalization with conservative no-auto-merge policy.

Preserves raw source names, strips/standardizes legal-entity suffixes only
for candidate matching, and marks uncertain entities as ``pending_review``
instead of risking incorrect merges.
"""
from __future__ import annotations

import re
from typing import Optional

from .models import MerchantBankerAssignment, SourceName

# Verified canonical mapping of well-known SEBI-registered BRLMs (exact normalized
# key -> canonical Preqt name). Only exact/verified aliases are auto-verified;
# everything else remains ``pending_review``.
VERIFIED_BANKER_ALIASES: dict[str, tuple[str, Optional[str]]] = {
    "jm financial": ("JM Financial Limited", "INM000010361"),
    "jm financial consultants": ("JM Financial Limited", "INM000010361"),
    "jm financial institutional securities": ("JM Financial Limited", "INM000010361"),
    "icici securities": ("ICICI Securities Limited", "INM000011179"),
    "kotak mahindra capital": ("Kotak Mahindra Capital Company Limited", "INM000008704"),
    "kotak mahindra capital company": ("Kotak Mahindra Capital Company Limited", "INM000008704"),
    "axis capital": ("Axis Capital Limited", "INM000012029"),
    "sbi capital markets": ("SBI Capital Markets Limited", "INM000003531"),
    "sbicaps": ("SBI Capital Markets Limited", "INM000003531"),
    "morgan stanley india": ("Morgan Stanley India Company Private Limited", "INM000011203"),
    "morgan stanley india company": ("Morgan Stanley India Company Private Limited", "INM000011203"),
    "citigroup global markets india": ("Citigroup Global Markets India Private Limited", "INM000010718"),
    "goldman sachs india securities": ("Goldman Sachs (India) Securities Private Limited", "INM000011054"),
    "jp morgan india": ("J.P. Morgan India Private Limited", "INM000002970"),
    "j p morgan india": ("J.P. Morgan India Private Limited", "INM000002970"),
    "bofa securities india": ("BofA Securities India Limited", "INM000011625"),
    "iifl securities": ("IIFL Securities Limited", "INM000010940"),
    "iifl capital services": ("IIFL Capital Services Limited", "INM000010940"),
    "motilal oswal investment advisors": ("Motilal Oswal Investment Advisors Limited", "INM000011005"),
    "edelweiss financial services": ("Edelweiss Financial Services Limited", "INM0000010650"),
    "nuvama wealth management": ("Nuvama Wealth Management Limited", None),
    "jefferies india": ("Jefferies India Private Limited", "INM000011443"),
    "nomura financial advisory and securities india": (
        "Nomura Financial Advisory and Securities (India) Private Limited",
        "INM000011419",
    ),
    "hsbc securities and capital markets india": (
        "HSBC Securities and Capital Markets (India) Private Limited",
        "INM000010353",
    ),
    "dam capital advisors": ("DAM Capital Advisors Limited", "INM000012476"),
    "ambit": ("Ambit Private Limited", "INM000010585"),
    "centrum capital": ("Centrum Capital Limited", "INM000010445"),
    "hem securities": ("Hem Securities Limited", "INM000010981"),
    "gyr capital advisors": ("GYR Capital Advisors Private Limited", "INM000012810"),
    "beeline capital advisors": ("Beeline Capital Advisors Private Limited", "INM000012917"),
    "shreni shares": ("Shreni Shares Limited", "INM000012759"),
    "holani consultants": ("Holani Consultants Private Limited", "INM000012467"),
    "corpwise advisors": ("Corporate CapitalVentures Private Limited", None),
    "corporate capitalventures": ("Corporate CapitalVentures Private Limited", "INM000012276"),
    "uniaxial": ("Unistone Capital Private Limited", None),
    "unistone capital": ("Unistone Capital Private Limited", "INM000012449"),
    "pantone": ("Pantomath Capital Advisors Private Limited", None),
    "pantomath capital advisors": ("Pantomath Capital Advisors Private Limited", "INM000012110"),
    "dsp merrill lynch": ("DSP Merrill Lynch Limited", None),
    "enam financial consultants": ("Enam Financial Consultants Private Limited", None),
    "jm morgan stanley": ("JM Morgan Stanley Private Limited", None),
    "allianz securities": ("Allianz Securities Limited", None),
    "khandwala securities": ("Khandwala Securities Limited", None),
    "keynote corporate services": ("Keynote Corporate Services Limited", None),
    "chartered capital and investment": ("Chartered Capital And Investment Limited", None),
    "microsec capital": ("Microsec Capital Limited", None),
}

_SUFFIX_RE = re.compile(
    r"\b(private\s+limited|pvt\.?\s*ltd\.?|limited|ltd\.?|inc\.?|llp|co\.?)\b",
    re.IGNORECASE,
)


def _stem_key(name: str) -> str:
    s = re.sub(r"[().,&]+", " ", name.lower())
    s = _SUFFIX_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_merchant_banker_name(raw_name: str) -> tuple[str, str, float]:
    """Return ``(normalized_candidate, review_status, confidence)``.

    - Exact match in ``VERIFIED_BANKER_ALIASES`` -> ``("...", "verified", 0.98)``.
    - Otherwise tidy whitespace & standard suffix ``Ltd`` -> ``Limited`` as a
      candidate, but mark ``pending_review`` (never auto-merged blindly).
    """
    cleaned = re.sub(r"\s+", " ", (raw_name or "").strip())
    if not cleaned:
        return "", "unresolved", 0.0

    key = _stem_key(cleaned)
    if key in VERIFIED_BANKER_ALIASES:
        canonical, _ = VERIFIED_BANKER_ALIASES[key]
        return canonical, "verified", 0.98

    # Conservative standardization: normalize trailing "Ltd." / "Pvt. Ltd."
    candidate = re.sub(r"\bPvt\.?\s*Ltd\.?$", "Private Limited", cleaned, flags=re.IGNORECASE)
    candidate = re.sub(r"\bLtd\.?$", "Limited", candidate, flags=re.IGNORECASE)
    return candidate, "pending_review", 0.75


def split_merchant_bankers(raw_text: str) -> list[str]:
    """Split a multi-BRLM string into individual raw names without breaking 'Co., Ltd.'."""
    if not raw_text or not raw_text.strip():
        return []
    # Split on newlines, semicolons, pipes, numbered bullets, or ' and ' between firms
    text = re.sub(r"\s*\|\s*|\s*;\s*|\r?\n+", "\n", raw_text.strip())
    parts: list[str] = []
    for chunk in text.split("\n"):
        # Also split on commas only when followed by a capital letter and not "Ltd"
        subparts = re.split(r",\s+(?=[A-Z][a-zA-Z0-9&.\s]{3,})", chunk)
        for p in subparts:
            p = re.sub(r"^\d+[.)]\s*", "", p).strip(" ,;-")
            if p and p.lower() not in {"na", "n/a", "-", "nil", "none"}:
                parts.append(p)
    # Deduplicate preserving order
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        k = p.lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def build_assignment(
    raw_name: str,
    *,
    source: SourceName,
    source_url: Optional[str] = None,
    source_identifier: Optional[str] = None,
    role: str = "BRLM",
    sebi_registration_no: Optional[str] = None,
    website: Optional[str] = None,
) -> MerchantBankerAssignment:
    norm, status, conf = normalize_merchant_banker_name(raw_name)
    key = _stem_key(raw_name)
    if not sebi_registration_no and key in VERIFIED_BANKER_ALIASES:
        sebi_registration_no = VERIFIED_BANKER_ALIASES[key][1]
    return MerchantBankerAssignment(
        raw_name=raw_name.strip(),
        normalized_name=norm,
        role=role,
        sebi_registration_no=sebi_registration_no,
        website=website,
        source=source,
        source_url=source_url,
        source_identifier=source_identifier,
        review_status=status,  # type: ignore[arg-type]
        confidence=conf,
    )
