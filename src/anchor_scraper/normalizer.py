"""Investor name normalization without merging distinct legal entities."""
from __future__ import annotations

import re


def normalize_investor_name(raw_name: str) -> str:
    """Normalize whitespace, line breaks, and PDF/OCR formatting artifacts.

    Preserves fund, scheme, class, and sub-account identifiers so separate legal
    entities are never merged.
    """
    if not raw_name:
        return ""
    s = raw_name.replace("\r\n", " ").replace("\n", " ").replace("\t", " ")
    # Collapse OCR/PDF artifacts around slashes and hyphens
    s = re.sub(r"\s*/\s*", "/", s)
    s = re.sub(r"\s*&\s*", " & ", s)
    # Remove stray leading/trailing bullets or punctuation
    s = re.sub(r"^[\s\-–—•·.|]+|[\s|]+$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s
