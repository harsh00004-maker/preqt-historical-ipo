"""Investor name normalization without merging distinct legal entities."""
from __future__ import annotations

import functools
import re
from pathlib import Path

_DOMAIN_WORDS: frozenset[str] = frozenset(
    {
        # Common Indian & global AMC / institutional / fund terms
        "3p", "a", "aarth", "abakkus", "absl", "aditya", "advantage", "advisors", "aif", "alpha",
        "alternative", "amc", "amundi", "an", "and", "apah", "arbitrage", "argan", "ashoka", "asset",
        "allocation", "auto", "axis", "bajaj", "balanced", "bandhan", "bank", "banking",
        "baroda", "belgrave", "benefit", "beta", "bharat", "birla", "bluechip", "bnp",
        "bofa", "bond", "build", "canara", "cap", "capital", "chartered", "children's",
        "childrens", "citigroup", "co", "commercial", "consumption", "contra", "copthall", "corporate", "credit",
        "debt", "digital", "direct", "dsp", "dynamic", "edelweiss", "elss", "emerging",
        "energy", "equity", "esg", "etf", "finance", "financial", "flexi", "flexicap",
        "focused", "fof", "for", "franklin", "fund", "funds", "generale", "global", "gilt", "goldman",
        "government", "growth", "hdfc", "healthcare", "hedgehogs", "holdings", "hsbc",
        "hybrid", "i", "icici", "idfc", "ifsc", "ii", "iii", "in", "income", "index",
        "india", "indian", "infra", "infrastructure", "insurance", "integrated", "invesco",
        "investment", "investments", "it", "iv", "jm", "jpmorgan", "kotak", "large", "largecap",
        "leasing", "lic", "life", "limited", "liquid", "logistics", "ltd", "magnum",
        "mahindra", "malabar", "management", "manufacture", "manufacturing", "manulife", "mauritius", "mf",
        "mid", "midcap", "mirae", "mnc", "momentum", "moon", "morgan", "motilal", "multi", "multicap",
        "mutual", "new", "nippon", "niveshaay", "nomura", "nuvama", "odi", "of", "opportunities", "opportunity",
        "option", "oswal", "overnight", "paribas", "partners", "pension", "pgim",
        "pharma", "plan", "power", "private", "prudential", "psu", "pte", "pvt", "quant",
        "regular", "retirement", "risk", "road", "robeco", "sachs", "saver", "savings", "sbi",
        "scheme", "series", "services", "shubhkam", "silk", "small", "smallcap", "societe",
        "solution", "stanley", "star", "steadview", "subhkam", "sun", "sundaram", "tata", "tax", "tech",
        "templeton", "the", "trading", "transportation", "trust", "union", "uti", "v", "value",
        "ventures", "vijit", "white", "whiteoak", "winro", "1m",
    }
)


@functools.lru_cache(maxsize=1)
def _load_word_scores() -> dict[str, float]:
    """Build word log-probability/score map from domain terms + system dictionary."""
    scores: dict[str, float] = {}
    dict_path = Path("/usr/share/dict/words")
    if dict_path.exists():
        try:
            for line in dict_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                w = line.strip()
                if not w or "'" in w:
                    continue
                wl = w.lower()
                if len(wl) >= 3 and wl.isalpha():
                    # Prefer longer dictionary words over tiny fragments
                    scores[wl] = max(scores.get(wl, -100.0), float(len(wl)) * 0.8)
        except OSError:
            pass
    for dw in _DOMAIN_WORDS:
        # Domain words get a strong boost over generic dictionary words
        scores[dw] = max(scores.get(dw, 0.0), float(len(dw)) * 1.5 + 2.0)
    return scores


def _segment_allcaps_token(tok: str) -> str:
    """Segment a long space-less token (e.g. SUBHKAMVENTURESIPVTLTD) via DP."""
    if len(tok) < 7 or not re.match(r"^[A-Za-z0-9'&]+$", tok):
        return tok
    # Split off trailing/leading punctuation or numbers only inside DP
    scores = _load_word_scores()
    low = tok.lower()
    n = len(low)
    dp: list[tuple[float, int]] = [(-1e9, -1)] * (n + 1)
    dp[0] = (0.0, 0)

    for i in range(n):
        if dp[i][1] == -1:
            continue
        for j in range(i + 1, min(n, i + 24) + 1):
            sub = low[i:j]
            sc = scores.get(sub)
            if sc is None:
                if sub.isdigit() and len(sub) <= 3:
                    sc = 1.0
                elif len(sub) == 1 and sub in ("i", "a"):
                    sc = 0.5
                elif len(sub) <= 2:
                    # Never shred unknown words into 1-2 letter fragments (e.g. NU V A M A)
                    sc = -15.0
                else:
                    # Keep unknown proper nouns intact rather than splitting them
                    sc = -float(len(sub)) * 0.4 - 2.0
            cand = dp[i][0] + sc
            if cand > dp[j][0]:
                dp[j] = (cand, i)

    if dp[n][1] == -1 or dp[n][0] <= 0.0:
        return tok

    parts: list[str] = []
    cur = n
    while cur > 0:
        prev = dp[cur][1]
        parts.append(tok[prev:cur])
        cur = prev
    parts.reverse()
    if len(parts) <= 1:
        return tok
    return " ".join(parts)


def segment_concatenated_words(text: str) -> str:
    """Restore spaces in OCR-concatenated CamelCase or ALL-CAPS investor names."""
    if not text:
        return text
    # 1. Split obvious A/C prefix & CamelCase boundaries first
    s = re.sub(r"\b(A/C)([A-Za-z])", r"\1 \2", text, flags=re.I)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    s = re.sub(r"([A-Z]{2,})([A-Z][a-z])", r"\1 \2", s)

    # 2. Segment any remaining long space-less tokens (e.g. 3PINDIAEQUITYFUND1M)
    out_tokens: list[str] = []
    for tok in s.split():
        # Preserve hyphenated/parenthesized/dotted wrappers
        m = re.match(r"^([(\[\"]*)([A-Za-z0-9'&.-]+)([)\]\"]*)$", tok)
        if m and len(m.group(2)) >= 7:
            lead, core, trail = m.group(1), m.group(2), m.group(3)
            if "-" in core:
                seg_core = "-".join(_segment_allcaps_token(p) for p in core.split("-"))
            elif "." in core:
                seg_core = ".".join(_segment_allcaps_token(p) for p in core.split("."))
            elif "(" in core and ")" in core:
                seg_core = re.sub(r"([A-Za-z0-9'&]+)", lambda mm: _segment_allcaps_token(mm.group(1)), core)
            else:
                seg_core = _segment_allcaps_token(core)
            out_tokens.append(f"{lead}{seg_core}{trail}")
        else:
            out_tokens.append(tok)
    return " ".join(out_tokens)


def normalize_investor_name(raw_name: str) -> str:
    """Normalize whitespace, line breaks, and PDF/OCR formatting artifacts.

    Preserves fund, scheme, class, and sub-account identifiers so separate legal
    entities are never merged.
    """
    if not raw_name:
        return ""
    s = raw_name.replace("\r\n", " ").replace("\n", " ").replace("\t", " ")
    # Collapse OCR/PDF artifacts around slashes, parentheses, and hyphens
    s = re.sub(r"\s*/\s*", "/", s)
    s = re.sub(r"([A-Za-z])\(", r"\1 (", s)
    s = re.sub(r"\s*&\s*", " & ", s)
    # Remove stray leading/trailing bullets or punctuation
    s = re.sub(r"^[\s\-–—•·.|]+|[\s|]+$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = segment_concatenated_words(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s
