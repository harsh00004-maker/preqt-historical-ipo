"""Multi-page Anchor Investor table extractor for digital and scanned BSE PDFs."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pymupdf

from .detector import AnchorDocumentAnalysis
from .models import AnchorDocumentCandidate, AnchorInvestorEntry
from .normalizer import normalize_investor_name, segment_concatenated_words
from .utils import to_float

log = logging.getLogger(__name__)

_SUBTABLE_STOP_RE = re.compile(
    r"scheme[\s\-]*wise\s*detail|mutual\s*fund\s*scheme|out\s*of\s*the\s*total\s*allocation|"
    r"we\s*request\s*you|name\s*of\s*(?:the\s*)?mutual\s*fund",
    re.I,
)
_NOISE_ROW_RE = re.compile(
    r"(?:corp\.?\s*&\s*regd\.?\s*office|corporate\s*office|regd\.?\s*office|registered\s*office|"
    r"cin\s*no|website\s*:|tel\s*:|fax\s*:|email\s*:|phone\s*nos?\s*:|"
    r"pro\s*v\s*i\s*ding\s+ground\s+transport|shares\s*\(.*per.*investor|"
    r"\b[LU](?:\s*\d){5}\s*[A-Z]{2}(?:\s*\d){4}\s*(?:PLC|PTC)(?:\s*\d){6}\b|"
    r"\bsector[\s\-]+\d+.*(?:gurugram|gurgaon|noida)|"
    r"^\s*(?:india|mumbai|bengaluru|bangalore|delhi|new\s*delhi|gurugram|gurgaon|chennai|kolkata|hyderabad|pune|"
    r"the\s+chambers,?|phone\s*no\.?:?)\s*$)",
    re.I,
)
_TOTAL_ROW_RE = re.compile(r"^\s*(?:total|grand\s+total)\b", re.I)
_SR_NO_RE = re.compile(r"^\s*(\d{1,4})[.)]?\s*$")
_SR_PREFIX_RE = re.compile(r"^\s*(\d{1,4})(?:[.)]|\s+(?=[A-Z]))\s*(.+)$")
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_NUM_TOKEN_RE = re.compile(r"\d[\d,]*(?:\.\d+)?%?")


@dataclass
class TableExtractionResult:
    investors: list[AnchorInvestorEntry] = field(default_factory=list)
    table_total_shares: Optional[float] = None
    table_total_amount: Optional[float] = None
    found_total_row: bool = False
    table_found: bool = False
    extraction_method: str = "none"  # "pymupdf_tables" | "text_lines" | "none"
    notes: list[str] = field(default_factory=list)


def _find_repeated_page_lines(pages_text: list[str]) -> set[str]:
    """Identify header/footer lines repeated across multiple pages."""
    if len(pages_text) < 2:
        return set()
    counts: dict[str, int] = {}
    for page_txt in pages_text:
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in page_txt.splitlines() if ln.strip()]
        edge_lines = set(lines[:10] + lines[-10:])
        for ln in edge_lines:
            low = ln.lower()
            if len(ln) < 4 or _TOTAL_ROW_RE.match(ln) or _SR_PREFIX_RE.match(ln):
                continue
            if "name of" in low and "anchor" in low:
                continue
            counts[low] = counts.get(low, 0) + 1
    return {k for k, v in counts.items() if v >= 2}


_HEADER_LEAK_RE = re.compile(
    r"^(?:(?:no\.?\s*)?(?:equity\s+anchor|anchor\s+investor|name\s+of\s+anchor).*?(?:per\s+equity\s+share\s*\)?|allocation\s+price[^)]*\)|total\s+amount[^)]*\))\s*|"
    r"shares\s+allocated\s+[\d,\s]+)",
    re.I,
)
_BAD_NAME_WORDS: frozenset[str] = frozenset({"fund", "limited", "ltd", "india", "trust", "capital"})


def _clean_investor_name(name: str) -> str:
    cleaned = _HEADER_LEAK_RE.sub("", name or "").strip()
    return re.sub(r"\s+", " ", cleaned)


def _is_bad_investor_name(name: str) -> bool:
    s = (name or "").strip()
    if not s or len(s) < 3:
        return True
    if re.fullmatch(r"[\d,.\s]+", s):
        return True
    if s.lower() in _BAD_NAME_WORDS:
        return True
    return False


def _clean_cell(val: object) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val)).strip()


def _compact_row(raw_row: list[object]) -> list[str]:
    return [_clean_cell(c) for c in raw_row if _clean_cell(c)]


def _map_header_columns(cells: list[str]) -> Optional[dict[str, int]]:
    """Map column indices from a table header row."""
    lows = [c.lower() for c in cells]
    joined = " ".join(lows)
    if not ("investor" in joined or "name of" in joined) or not (
        "share" in joined or "amount" in joined or "allocated" in joined
    ):
        return None
    if "mutual fund scheme" in joined and "anchor investor" not in joined:
        return None

    col_map: dict[str, int] = {}
    for idx, h in enumerate(lows):
        if ("sr" in h or "s.no" in h or "sl" in h or h == "no.") and "sr_no" not in col_map:
            col_map["sr_no"] = idx
        elif ("name" in h or "investor" in h) and "investor_name" not in col_map:
            col_map["investor_name"] = idx
        elif ("share" in h or "equity" in h) and "price" not in h and "shares" not in col_map:
            col_map["shares"] = idx
        elif ("%" in h or "percent" in h) and "pct" not in col_map:
            col_map["pct"] = idx
        elif ("price" in h or "bid price" in h) and "price" not in col_map:
            col_map["price"] = idx
        elif "amount" in h and "amount" not in col_map:
            col_map["amount"] = idx

    if "investor_name" in col_map and ("shares" in col_map or "amount" in col_map):
        return col_map
    return None


def _parse_pct(s: str) -> Optional[float]:
    if not s:
        return None
    m = _PCT_RE.search(s)
    if m:
        return to_float(m.group(1))
    val = to_float(s.replace("%", ""))
    return val


def _is_header_like(cells: list[str]) -> bool:
    joined = " ".join(cells).lower()
    return (
        ("name of" in joined or "anchor investor" in joined)
        and ("shares" in joined or "amount" in joined or "allocated" in joined)
    )


def _row_from_compact_cells(
    cells: list[str],
    col_map: Optional[dict[str, int]],
    default_price: Optional[float],
    cand: AnchorDocumentCandidate,
    analysis: AnchorDocumentAnalysis,
) -> Optional[AnchorInvestorEntry]:
    """Parse a compacted table row into an AnchorInvestorEntry."""
    if not cells:
        return None

    # Positional extraction when col_map indices align with compact cells
    sr_no: Optional[int] = None
    name_parts: list[str] = []
    nums: list[tuple[str, float, bool]] = []  # (raw, val, is_pct)

    for idx, cell in enumerate(cells):
        if idx == 0:
            m_sr = _SR_NO_RE.match(cell)
            if m_sr:
                sr_no = int(m_sr.group(1))
                continue
        if "%" in cell:
            p = _parse_pct(cell)
            if p is not None and 0.0 <= p <= 100.0:
                nums.append((cell, p, True))
                continue
        v = to_float(cell)
        if v is not None and re.fullmatch(r"[\d,]+(?:\.\d+)?", cell.replace("₹", "").replace("Rs.", "").strip()):
            nums.append((cell, v, False))
        else:
            name_parts.append(cell)

    raw_name = " ".join(name_parts).strip()
    if not raw_name or len(raw_name) < 2:
        return None

    # Skip subtotal/header/footer noise
    if _TOTAL_ROW_RE.match(raw_name) or _NOISE_ROW_RE.search(raw_name) or _is_header_like(cells):
        return None

    shares: Optional[float] = None
    pct: Optional[float] = None
    price: Optional[float] = default_price
    amount: Optional[float] = None

    for _, val, is_pct in nums:
        if is_pct:
            pct = val

    non_pct = [val for _, val, is_pct in nums if not is_pct]
    if col_map and len(cells) >= max(col_map.values()) + 1:
        # Use column map if compact row length matches header width
        if "shares" in col_map:
            shares = to_float(cells[col_map["shares"]])
        if "pct" in col_map and pct is None:
            pct = _parse_pct(cells[col_map["pct"]])
        if "price" in col_map:
            px = to_float(cells[col_map["price"]])
            if px is not None and px > 0:
                price = px
        if "amount" in col_map:
            amount = to_float(cells[col_map["amount"]])
    elif non_pct:
        # Heuristic assignment by magnitude / price match
        if len(non_pct) == 4:
            # Usually: shares, pct (without % sign), price, amount
            sorted_vals = sorted(non_pct)
            if pct is None and sorted_vals[0] <= 100.0:
                pct = sorted_vals[0]
                non_pct = [v for v in non_pct if v != sorted_vals[0]]
        if len(non_pct) == 3:
            # Usually: shares, price, amount OR shares, amount, price
            if default_price and abs(non_pct[1] - default_price) <= 1.0:
                shares, price, amount = non_pct[0], non_pct[1], non_pct[2]
            elif default_price and abs(non_pct[2] - default_price) <= 1.0:
                shares, amount, price = non_pct[0], non_pct[1], non_pct[2]
            else:
                # Largest is amount, smallest is price, middle is shares
                sorted_vals = sorted(non_pct)
                price, shares, amount = sorted_vals[0], sorted_vals[1], sorted_vals[2]
        elif len(non_pct) == 2:
            # Usually shares and amount
            shares, amount = min(non_pct), max(non_pct)
            if default_price and abs(shares - default_price) <= 0.5 and amount > shares:
                # Unlikely both shares & price without amount
                pass
        elif len(non_pct) == 1:
            shares = non_pct[0]

    if shares is None and amount is None:
        return None

    raw_name = segment_concatenated_words(raw_name)
    return AnchorInvestorEntry(
        ipo_id=cand.ipo_id,
        sr_no=sr_no,
        investor_name=raw_name,
        normalized_investor_name=normalize_investor_name(raw_name),
        shares_allocated=shares,
        allocation_price=price,
        allocation_amount=amount,
        percentage_of_anchor_portion=pct,
        anchor_bidding_date=analysis.anchor_bidding_date,
        source=cand.source,
        source_url=cand.url,
        document_date=analysis.document_date or cand.document_date,
    )


def _extract_with_pymupdf_tables(
    pdf_path: Path,
    cand: AnchorDocumentCandidate,
    analysis: AnchorDocumentAnalysis,
    *,
    max_pages: int = 40,
) -> TableExtractionResult:
    res = TableExtractionResult(extraction_method="pymupdf_tables")
    doc = pymupdf.open(str(pdf_path))
    col_map: Optional[dict[str, int]] = None
    in_anchor_table = False
    stop_all = False

    try:
        limit = min(len(doc), max_pages)
        for page_idx in range(limit):
            if stop_all:
                break
            page = doc[page_idx]
            page_txt = analysis.pages_text[page_idx] if page_idx < len(analysis.pages_text) else ""
            if in_anchor_table and _SUBTABLE_STOP_RE.search(page_txt) and res.found_total_row:
                break

            tabs = page.find_tables()
            if not tabs.tables:
                continue

            for tab in tabs.tables:
                if stop_all:
                    break
                raw_rows = tab.extract()
                if not raw_rows:
                    continue

                # Check if this table is a post-TOTAL mutual fund sub-table
                first_non_empty = next((_compact_row(r) for r in raw_rows if _compact_row(r)), [])
                first_joined = " ".join(first_non_empty).lower()
                if (
                    "mutual fund scheme" in first_joined
                    or "name of scheme" in first_joined
                    or ("scheme" in first_joined and "anchor investor" not in first_joined)
                ):
                    if in_anchor_table or res.investors:
                        stop_all = True
                    continue

                # Merge multi-row split headers at top of table (e.g. Zinka Logistics)
                if len(raw_rows) >= 2 and not _SR_NO_RE.match((_compact_row(raw_rows[1]) or [""])[0]):
                    merged_hdr = list(_compact_row(raw_rows[0]))
                    hdr_consume = 1
                    for hr in raw_rows[1:5]:
                        hc = _compact_row(hr)
                        if not hc or _SR_NO_RE.match(hc[0]):
                            break
                        h_low = " ".join(hc).lower()
                        if any(k in h_low for k in ("equity", "shares", "allocated", "portion", "price", "share)", "amount", "no.")):
                            merged_hdr.extend(hc)
                            hdr_consume += 1
                        else:
                            break
                    if hdr_consume > 1 and _is_header_like(merged_hdr):
                        in_anchor_table = True
                        res.table_found = True
                        raw_rows = raw_rows[hdr_consume:]

                for raw_row in raw_rows:
                    cells = _compact_row(raw_row)
                    if not cells:
                        continue

                    # Check for header row (may span multiple lines/rows in find_tables)
                    maybe_map = _map_header_columns(cells)
                    if maybe_map is not None:
                        col_map = maybe_map
                        in_anchor_table = True
                        res.table_found = True
                        continue

                    if _is_header_like(cells):
                        in_anchor_table = True
                        res.table_found = True
                        continue

                    # Check for TOTAL row (explicit "Total" or nameless numeric summary row)
                    joined_first = " ".join(cells[:2]).lower()
                    is_named_total = _TOTAL_ROW_RE.match(joined_first) or any(
                        c.lower() == "total" for c in cells[:2]
                    )
                    all_numeric_cells = all(
                        to_float(c.replace("%", "")) is not None for c in cells
                    )
                    if is_named_total or (all_numeric_cells and len(cells) >= 2 and res.investors):
                        if in_anchor_table or res.investors:
                            res.found_total_row = True
                            nums = [to_float(c) for c in cells if "%" not in c and to_float(c) is not None]
                            if len(nums) >= 2:
                                res.table_total_shares = min(nums[0], nums[-1])
                                res.table_total_amount = max(nums[0], nums[-1])
                            elif len(nums) == 1:
                                res.table_total_shares = nums[0]
                            stop_all = True
                            break

                    if not in_anchor_table:
                        # Handle continuation page where header wasn't repeated
                        if col_map is not None and _SR_NO_RE.match(cells[0]):
                            in_anchor_table = True
                        else:
                            continue

                    entry = _row_from_compact_cells(
                        cells,
                        col_map,
                        analysis.anchor_allocation_price,
                        cand,
                        analysis,
                    )
                    if entry is not None:
                        res.investors.append(entry)
    finally:
        doc.close()

    return res


def _extract_from_text_lines(
    cand: AnchorDocumentCandidate,
    analysis: AnchorDocumentAnalysis,
) -> TableExtractionResult:
    """Line-based fallback extractor for scanned PDFs or borderless tables."""
    res = TableExtractionResult(extraction_method="text_lines")
    in_table = False
    stop_all = False
    pending_sr: Optional[int] = None
    pending_name_lines: list[str] = []

    def _flush_if_numeric_tail(line: str) -> bool:
        nonlocal pending_sr, pending_name_lines
        tokens = _NUM_TOKEN_RE.findall(line)
        # Expect at least 2 numeric tokens (e.g. shares + pct, or shares + amount)
        if len(tokens) < 2:
            return False
        # Must have a number >= 100 (shares or amount)
        vals: list[tuple[float, bool]] = []
        for t in tokens:
            is_pct = t.endswith("%")
            v = to_float(t.rstrip("%"))
            if v is not None:
                vals.append((v, is_pct))
        if not any(v >= 100 and not is_pct for v, is_pct in vals):
            return False

        # Text before first numeric token on the same line may belong to investor name
        first_m = _NUM_TOKEN_RE.search(line)
        prefix_txt = line[: first_m.start()].strip() if first_m else ""
        m_sr = _SR_PREFIX_RE.match(prefix_txt)
        if m_sr:
            pending_sr = int(m_sr.group(1))
            prefix_txt = m_sr.group(2).strip()
        if prefix_txt:
            pending_name_lines.append(prefix_txt)

        raw_name = " ".join(pending_name_lines).strip()
        pending_name_lines = []
        sr_val = pending_sr
        pending_sr = None

        if not raw_name or len(raw_name) < 3:
            return True

        pct = next((v for v, is_pct in vals if is_pct and 0 <= v <= 100), None)
        non_pct = [v for v, is_pct in vals if not is_pct]
        # Strip leading sr_no if it leaked into non_pct
        if sr_val is not None and non_pct and non_pct[0] == float(sr_val):
            non_pct = non_pct[1:]
        shares: Optional[float] = None
        price: Optional[float] = analysis.anchor_allocation_price
        amount: Optional[float] = None

        if len(non_pct) >= 3:
            if price and any(abs(v - price) <= max(2.0, price * 0.02) for v in non_pct):
                remaining = [v for v in non_pct if abs(v - price) > max(2.0, price * 0.02)]
                if len(remaining) >= 2:
                    shares, amount = min(remaining), max(remaining)
                elif len(remaining) == 1:
                    shares = remaining[0]
            else:
                s_vals = sorted(non_pct[-3:])
                cand_px, shares, amount = s_vals[0], s_vals[1], s_vals[2]
                if price is None:
                    price = cand_px
        elif len(non_pct) == 2:
            # If one of them is close to known allocation price, the other is shares or amount
            if price and abs(min(non_pct) - price) <= max(2.0, price * 0.02):
                big = max(non_pct)
                if big > price * 500:
                    amount = big
                    shares = round(amount / price)
                else:
                    shares = big
                    amount = round(shares * price, 2)
            else:
                shares, amount = min(non_pct), max(non_pct)
        elif len(non_pct) == 1:
            shares = non_pct[0]

        res.investors.append(
            AnchorInvestorEntry(
                ipo_id=cand.ipo_id,
                sr_no=sr_val,
                investor_name=segment_concatenated_words(raw_name),
                normalized_investor_name=normalize_investor_name(raw_name),
                shares_allocated=shares,
                allocation_price=price,
                allocation_amount=amount,
                percentage_of_anchor_portion=pct,
                anchor_bidding_date=analysis.anchor_bidding_date,
                source=cand.source,
                source_url=cand.url,
                document_date=analysis.document_date or cand.document_date,
            )
        )
        return True

    repeated_lines = _find_repeated_page_lines(analysis.pages_text)
    for page_txt in analysis.pages_text:
        if stop_all:
            break
        for raw_line in page_txt.splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip()
            if not line:
                continue
            low = line.lower()
            if low in repeated_lines or _NOISE_ROW_RE.search(line):
                continue

            if in_table and _SUBTABLE_STOP_RE.search(line):
                stop_all = True
                break

            if not in_table:
                if (
                    ("name of" in low and "anchor" in low)
                    or ("sr." in low and "equity shares" in low)
                    or ("name" in low and ("equity" in low or "totalamount" in low))
                ):
                    in_table = True
                    res.table_found = True
                continue

            if _TOTAL_ROW_RE.match(line):
                res.found_total_row = True
                nums = [
                    to_float(t)
                    for t in _NUM_TOKEN_RE.findall(line)
                    if not t.endswith("%") and to_float(t) is not None
                ]
                nums = [n for n in nums if n is not None and n >= 100]
                if len(nums) >= 2:
                    res.table_total_shares = min(nums[0], nums[-1])
                    res.table_total_amount = max(nums[0], nums[-1])
                elif len(nums) == 1:
                    res.table_total_shares = nums[0]
                stop_all = True
                break

            # Skip repeated page headers and footer noise
            if any(
                hdr in low
                for hdr in (
                    "name of anchor",
                    "no. of equity",
                    "percentage of anchor",
                    "bid price",
                    "total amount allocated",
                    "registered office",
                    "corporate office",
                    "sebi reg",
                    "cin:",
                    "of face value",
                    "share of face",
                    "allocated portion",
                    "per equity",
                    "value of",
                    "tel.",
                )
            ):
                continue

            if _flush_if_numeric_tail(line):
                continue

            m_sr_only = _SR_NO_RE.match(line)
            if m_sr_only:
                pending_sr = int(m_sr_only.group(1))
                pending_name_lines = []
                continue

            m_sr_pref = _SR_PREFIX_RE.match(line)
            if m_sr_pref:
                pending_sr = int(m_sr_pref.group(1))
                pending_name_lines = [m_sr_pref.group(2).strip()]
                continue

            if len(line) >= 2:
                pending_name_lines.append(line)

    return res


def _detect_page_grid(page: pymupdf.Page, dpi: int = 250) -> tuple[list[int], list[int]]:
    """Detect table vertical (x_bounds) and horizontal (y_bounds) grid lines at ``dpi``."""
    pix = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)
    w, h = pix.width, pix.height
    buf = pix.samples

    # 3-row sliding window catches slightly skewed (~0.5 deg) horizontal scan lines
    h_rows: list[int] = []
    for y in range(1, h - 1):
        row_prev = buf[(y - 1) * w : y * w]
        row_cur = buf[y * w : (y + 1) * w]
        row_next = buf[(y + 1) * w : (y + 2) * w]
        dark = sum(
            1
            for x in range(w)
            if row_prev[x] < 195 or row_cur[x] < 195 or row_next[x] < 195
        )
        if dark > w * 0.42:
            h_rows.append(y)

    h_lines: list[list[int]] = []
    for y in h_rows:
        if not h_lines or y - h_lines[-1][-1] > 5:
            h_lines.append([y, y])
        else:
            h_lines[-1][-1] = y
    y_bounds = [(a + b) // 2 for a, b in h_lines]
    if len(y_bounds) < 3:
        return [], []

    y_top, y_bot = y_bounds[0], y_bounds[-1]
    span_h = max(1, y_bot - y_top)
    v_cols: list[int] = []
    for x in range(1, w - 1):
        dark = sum(
            1
            for y in range(y_top, y_bot)
            if buf[y * w + x - 1] < 195 or buf[y * w + x] < 195 or buf[y * w + x + 1] < 195
        )
        if dark > span_h * 0.40:
            v_cols.append(x)

    v_lines: list[list[int]] = []
    for x in v_cols:
        if not v_lines or x - v_lines[-1][-1] > 5:
            v_lines.append([x, x])
        else:
            v_lines[-1][-1] = x
    x_bounds = [(a + b) // 2 for a, b in v_lines]
    return x_bounds, y_bounds


def _group_tsv_lines(words: list[dict], y_tol: int = 16) -> list[list[dict]]:
    """Group OCR TSV words into visual lines sorted top-to-bottom, left-to-right."""
    if not words:
        return []
    sorted_w = sorted(words, key=lambda w: (w["top"], w["left"]))
    lines: list[list[dict]] = []
    cur: list[dict] = [sorted_w[0]]
    cur_y = sorted_w[0]["top"]
    for w in sorted_w[1:]:
        if abs(w["top"] - cur_y) <= y_tol:
            cur.append(w)
        else:
            lines.append(sorted(cur, key=lambda x: x["left"]))
            cur = [w]
            cur_y = w["top"]
    if cur:
        lines.append(sorted(cur, key=lambda x: x["left"]))
    return lines


def _learn_tsv_columns(header_words: list[dict]) -> list[tuple[str, int]]:
    """Determine (col_name, center_x) from header band words (single-word or phrase boxes)."""
    anchors: dict[str, int] = {}
    for w in header_words:
        tl = w["text"].lower()
        cx = w["left"] + w["width"] // 2
        if any(k in tl for k in ("sr.", "s.no", "sl.", "sr no")) or tl in ("sr", "no."):
            anchors.setdefault("sr_no", cx)
        elif "name" in tl and "portion" not in tl and "percentage" not in tl:
            anchors["investor_name"] = cx
        elif "investor" in tl and "portion" not in tl and "percentage" not in tl and cx < anchors.get("shares", 10**9):
            anchors.setdefault("investor_name", cx)
        elif ("share" in tl or "equity" in tl) and "price" not in tl:
            anchors.setdefault("shares", cx)
        elif "amount" in tl and cx > anchors.get("shares", 0) + 100:
            anchors.setdefault("amount", cx)
        elif "%" in tl or "portion" in tl or "percentage" in tl:
            anchors.setdefault("pct", cx)
        elif "bid" in tl or "price" in tl:
            anchors.setdefault("price", cx)

    # Guard: investor_name must sit between sr_no and shares, never on top of pct/amount.
    if "sr_no" in anchors and "shares" in anchors and anchors["shares"] > anchors["sr_no"] + 120:
        inv_x = anchors.get("investor_name")
        if inv_x is None or inv_x >= anchors["shares"] - 30 or inv_x <= anchors["sr_no"] + 30:
            anchors["investor_name"] = anchors["sr_no"] + int((anchors["shares"] - anchors["sr_no"]) * 0.45)

    cols = sorted(((name, x) for name, x in anchors.items()), key=lambda item: item[1])
    return cols


def _extract_from_tsv_tables(
    cand: AnchorDocumentCandidate,
    analysis: AnchorDocumentAnalysis,
    pdf_path: Optional[Path] = None,
) -> TableExtractionResult:
    """Coordinate-aware table extractor for scanned PDFs using Tesseract TSV + grid lines."""
    res = TableExtractionResult(extraction_method="ocr_tsv_tables")
    if not any(analysis.pages_tsv):
        return res

    doc_grids: list[tuple[list[int], list[int]]] = []
    if pdf_path and pdf_path.exists():
        try:
            doc = pymupdf.open(str(pdf_path))
            try:
                for pi in range(min(len(doc), len(analysis.pages_tsv))):
                    doc_grids.append(_detect_page_grid(doc[pi], dpi=200))
            finally:
                doc.close()
        except Exception:  # noqa: BLE001
            doc_grids = []

    col_centers: list[tuple[str, int]] = []
    col_x_ranges: list[tuple[str, int, int]] = []  # (col_name, x0, x1)
    in_table = False
    stop_all = False

    cur_sr: Optional[int] = None
    cur_name: list[str] = []
    cur_shares: Optional[float] = None
    cur_amount: Optional[float] = None
    cur_pct: Optional[float] = None
    cur_price: Optional[float] = None

    def _flush_row() -> None:
        nonlocal cur_sr, cur_name, cur_shares, cur_amount, cur_pct, cur_price
        raw_name = segment_concatenated_words(" ".join(cur_name).strip())
        if raw_name and len(raw_name) >= 3 and (cur_shares is not None or cur_amount is not None):
            px = cur_price or analysis.anchor_allocation_price
            sh = cur_shares
            amt = cur_amount
            if sh is None and amt is not None and px:
                sh = round(amt / px)
            if px and sh and (amt is None or amt < sh):
                amt = round(sh * px, 2)
            res.investors.append(
                AnchorInvestorEntry(
                    ipo_id=cand.ipo_id,
                    sr_no=cur_sr,
                    investor_name=raw_name,
                    normalized_investor_name=normalize_investor_name(raw_name),
                    shares_allocated=sh,
                    allocation_price=px,
                    allocation_amount=amt,
                    percentage_of_anchor_portion=cur_pct,
                    anchor_bidding_date=analysis.anchor_bidding_date,
                    source=cand.source,
                    source_url=cand.url,
                    document_date=analysis.document_date or cand.document_date,
                )
            )
        cur_sr = None
        cur_name = []
        cur_shares = None
        cur_amount = None
        cur_pct = None
        cur_price = None

    for page_idx, page_words in enumerate(analysis.pages_tsv):
        if stop_all or not page_words:
            continue
        vis_lines = _group_tsv_lines(page_words)

        idx = 0
        while idx < len(vis_lines):
            line_words = vis_lines[idx]
            line_txt = " ".join(w["text"] for w in line_words)
            low = line_txt.lower()

            if in_table and _SUBTABLE_STOP_RE.search(line_txt):
                _flush_row()
                stop_all = True
                break

            # Detect table header band (1-4 lines)
            if (
                ("name" in low and "anchor" in low)
                or ("sr" in low and "shares" in low)
                or ("name" in low and ("equity" in low or "totalamount" in low))
                or (re.search(r"name\s+of\s*scheme", low) and not in_table)
                or ("name of the mutual fund scheme" in low)
            ):
                if "mutual fund scheme" in low or re.search(r"name\s+of\s*scheme", low):
                    if in_table:
                        _flush_row()
                        stop_all = True
                        break
                # Flush any prior row and clear letterhead/header fragments before starting new page/table header
                _flush_row()
                band_words = list(line_words)
                for b in range(1, 4):
                    if idx - b >= 0:
                        prev_words = vis_lines[idx - b]
                        prev_txt = " ".join(w["text"] for w in prev_words).lower()
                        if (
                            "following manner" in prev_txt
                            or "per equity share" in prev_txt
                            or len(prev_txt) > 70
                            or max(w["width"] for w in prev_words) > 450
                        ):
                            break
                        if any(
                            k in prev_txt
                            for k in ("percentage", "bid", "price", "amount", "no.of", "no. of", "sr.", "equity", "shares")
                        ):
                            band_words.extend(prev_words)
                        else:
                            break
                extra_advance = 0
                for j in range(1, 8):
                    if idx + j < len(vis_lines):
                        nxt_txt = " ".join(w["text"] for w in vis_lines[idx + j]).lower()
                        if (
                            re.search(r"\d+(?:\.\d+)?\s*%|\b\d[\d,]{3,}\b", nxt_txt)
                            or _SR_PREFIX_RE.match(nxt_txt)
                            or _SR_NO_RE.match(vis_lines[idx + j][0]["text"])
                        ):
                            break
                        if any(k in nxt_txt for k in ("no.", "allocated", "portion", "price", "share", "each)", "amount", "(rs.)", "equity", "no.of", "no. of", "%", "investor")):
                            band_words.extend(vis_lines[idx + j])
                            extra_advance = j
                        else:
                            break
                idx += extra_advance
                learned = _learn_tsv_columns(band_words)
                if len(learned) >= 3:
                    col_centers = learned
                    col_x_ranges = []
                    in_table = True
                    res.table_found = True
                    # Refine column ranges using detected PDF grid lines if available (skip noisy grids)
                    if pdf_path and page_idx < len(doc_grids):
                        xb, _ = doc_grids[page_idx]
                        if len(learned) + 1 <= len(xb) <= len(learned) * 2 + 2:
                            ranges: list[tuple[str, int, int]] = []
                            for cname, cx in learned:
                                for xi in range(len(xb) - 1):
                                    if xb[xi] <= cx <= xb[xi + 1] and (xb[xi + 1] - xb[xi]) >= 35:
                                        ranges.append((cname, xb[xi], xb[xi + 1]))
                                        break
                            if len(ranges) == len(learned):
                                col_x_ranges = ranges
                idx += 1
                continue

            if not in_table or not col_centers:
                idx += 1
                continue

            # If the page has horizontal grid lines, a grid boundary between the previous
            # visual line and this line separates table rows (handles multi-line centered Sr. No.).
            has_grid_rows = False
            crossed_grid = False
            if pdf_path and page_idx < len(doc_grids) and idx > 0:
                _, yb = doc_grids[page_idx]
                prev_y = min(w["top"] + w["height"] // 2 for w in vis_lines[idx - 1])
                cur_y_mid = min(w["top"] + w["height"] // 2 for w in line_words)
                # Only treat page as having table grid rows if a real table row band encloses cur_y_mid
                # (prevents letterhead/footer lines from suppressing row flushes).
                table_lines_y = [gy for gy in yb if prev_y - 250 <= gy <= cur_y_mid + 250]
                if len(table_lines_y) >= 2:
                    has_grid_rows = True
                    if any(prev_y < gy < cur_y_mid for gy in table_lines_y) and cur_name:
                        crossed_grid = True
                        _flush_row()

            if (
                _TOTAL_ROW_RE.match(low)
                or "total" == line_words[0]["text"].lower()
                or (
                    in_table
                    and len(res.investors) >= 2
                    and not re.search(r"[a-zA-Z]{3,}", line_txt)
                    and re.search(r"\b100(?:\.0{1,2})?\s*%", line_txt)
                )
            ):
                _flush_row()
                res.found_total_row = True
                nums = [
                    to_float(w["text"])
                    for w in line_words
                    if "%" not in w["text"] and to_float(w["text"]) is not None
                ]
                nums = [n for n in nums if n is not None and n >= 100]
                if len(nums) >= 2:
                    res.table_total_shares = min(nums[0], nums[-1])
                    res.table_total_amount = max(nums[0], nums[-1])
                elif len(nums) == 1:
                    res.table_total_shares = nums[0]
                stop_all = True
                break

            if any(
                ftr in low
                for ftr in (
                    "registered office",
                    "corporate office",
                    "sebi reg",
                    "cin:",
                    "tel.",
                    "www.",
                    "info@",
                    "gstin",
                    "page ",
                )
            ):
                idx += 1
                continue

            # Bucket each word into exact grid column range (or nearest center)
            buckets: dict[str, list[str]] = {name: [] for name, _ in col_centers}
            for w in line_words:
                cx = w["left"] + w["width"] // 2
                assigned = None
                if col_x_ranges:
                    for cname, x0, x1 in col_x_ranges:
                        if x0 <= cx <= x1:
                            assigned = cname
                            break
                if assigned is None:
                    assigned = min(col_centers, key=lambda c: abs(c[1] - cx))[0]
                buckets[assigned].append(w["text"])

            sr_txt = " ".join(buckets.get("sr_no", [])).strip()
            name_txt = " ".join(buckets.get("investor_name", [])).strip()
            sh_txt = " ".join(buckets.get("shares", [])).strip()
            amt_txt = " ".join(buckets.get("amount", [])).strip()
            pct_txt = " ".join(buckets.get("pct", [])).strip()
            px_txt = " ".join(buckets.get("price", [])).strip()

            m_sr = _SR_NO_RE.match(sr_txt)
            if m_sr is None and sr_txt:
                m_lead_sr = re.match(r"^(\d{1,3})(?:[.)])?\s+([A-Za-z].+)$", sr_txt)
                if m_lead_sr:
                    m_sr = m_lead_sr
                    name_txt = f"{m_lead_sr.group(2)} {name_txt}".strip()
            # Start new row on explicit Sr. No., or if a new numeric shares/amount arrives when current row already has one.
            # When inside the same horizontal grid band (has_grid_rows and not crossed_grid),
            # a mid-cell Sr. No. belongs to the current multi-line row rather than starting a new row.
            has_new_sh = bool(sh_txt and any(to_float(t) is not None for t in sh_txt.split()))
            has_new_amt = bool(amt_txt and any(to_float(t) is not None for t in amt_txt.split()))
            if m_sr and cur_sr is not None and int(m_sr.group(1)) < cur_sr and int(m_sr.group(1)) != 1 and cur_shares is None:
                name_txt = f"{m_sr.group(1)} {name_txt}".strip()
                m_sr = None
            is_next_sr = bool(m_sr and cur_sr is not None and int(m_sr.group(1)) != cur_sr)
            is_complete_prev_entity = bool(
                cur_sr is not None
                and cur_shares is not None
                and cur_amount is not None
                and cur_name
                and name_txt
                and not m_sr
                and not has_new_sh
                and not has_new_amt
                and re.search(
                    r"\b(?:FUND|LIMITED|LTD\.?|PORTFOLIO|SCHEME|PLAN|TRUST|VCC|LLP|INC\.?|PLC)\s*$",
                    " ".join(cur_name).strip(),
                    re.I,
                )
            )
            same_grid_cell = (
                has_grid_rows
                and not crossed_grid
                and not is_next_sr
                and not is_complete_prev_entity
                and not has_new_sh
                and not has_new_amt
                and (cur_shares is not None or cur_amount is not None)
            )
            centered_sr_for_cur_row = (
                m_sr is not None
                and cur_sr is None
                and not has_new_sh
                and not has_new_amt
                and (cur_shares is not None or cur_amount is not None)
            )
            empty_name_for_cur_nums = (
                not cur_name
                and not has_new_sh
                and not has_new_amt
                and (cur_shares is not None or cur_amount is not None)
            )
            leading_name_for_centered_sr = (
                m_sr is not None
                and cur_sr is None
                and cur_shares is None
                and cur_amount is None
                and bool(cur_name)
            )
            if same_grid_cell or centered_sr_for_cur_row or empty_name_for_cur_nums or leading_name_for_centered_sr:
                if m_sr and cur_sr is None:
                    cur_sr = int(m_sr.group(1))
            elif (
                m_sr
                or is_complete_prev_entity
                or (cur_shares is not None and has_new_sh)
                or (cur_amount is not None and has_new_amt)
                or (
                    not has_grid_rows
                    and cur_sr is not None
                    and cur_shares is not None
                    and cur_amount is not None
                    and cur_name
                    and name_txt
                )
            ):
                _flush_row()
                if m_sr:
                    cur_sr = int(m_sr.group(1))

            if name_txt:
                cur_name.append(name_txt)
            if sh_txt and cur_shares is None:
                v = to_float(sh_txt)
                if v is None:
                    for tok in sh_txt.split():
                        tv = to_float(tok)
                        if tv is not None and tv >= 10:
                            v = tv
                            break
                if v is not None and v >= 10:
                    cur_shares = v
            if amt_txt and cur_amount is None:
                v = to_float(amt_txt)
                if v is None:
                    for tok in amt_txt.split():
                        tv = to_float(tok)
                        if tv is not None and tv >= 100:
                            v = tv
                            break
                if v is not None and v >= 100:
                    cur_amount = v
            if pct_txt and cur_pct is None:
                v = _parse_pct(pct_txt)
                if v is not None and 0 <= v <= 100:
                    cur_pct = v
            if px_txt and cur_price is None:
                v = to_float(px_txt.split()[0])
                if v is not None and 5.0 <= v <= 100000:
                    cur_price = v

            idx += 1

    _flush_row()
    return _fill_missing_price_and_amount(res)


def _fill_missing_price_and_amount(
    res: TableExtractionResult,
    ref_total_shares: Optional[float] = None,
) -> TableExtractionResult:
    """Infer missing allocation_price/shares/amount, fix %/price swaps, and fix OCR scaling."""
    if res.table_total_shares is not None and res.table_total_shares < 1000:
        res.table_total_shares = None
    eff_total = ref_total_shares or res.table_total_shares
    res.investors = [
        inv for inv in res.investors
        if not _NOISE_ROW_RE.search(inv.investor_name or "")
    ]
    all_implied = [
        round(inv.allocation_amount / inv.shares_allocated, 2)
        for inv in res.investors
        if inv.shares_allocated
        and inv.shares_allocated > 0
        and inv.allocation_amount
        and inv.allocation_amount > inv.shares_allocated
    ]
    all_implied = [r for r in all_implied if r >= 5.0]
    if all_implied:
        all_implied.sort()
        consistent_imp = all_implied[len(all_implied) // 2]
        # Check if implied price (amount / shares) is consistent across the table
        agree = sum(1 for r in all_implied if abs(r - consistent_imp) / consistent_imp < 0.02)
        if agree >= max(2, int(len(all_implied) * 0.5)):
            for inv in res.investors:
                if (
                    inv.allocation_price is not None
                    and 0.0 < inv.allocation_price <= 100.0
                    and inv.percentage_of_anchor_portion is None
                    and abs(inv.allocation_price - consistent_imp) / consistent_imp > 0.25
                ):
                    inv.percentage_of_anchor_portion = inv.allocation_price
                    inv.allocation_price = consistent_imp
                elif (
                    inv.allocation_price is not None
                    and abs(inv.allocation_price - consistent_imp) / consistent_imp > 0.25
                    and inv.allocation_amount is not None
                    and inv.allocation_amount > consistent_imp * 10
                ):
                    exp_sh = round(inv.allocation_amount / consistent_imp)
                    if abs(inv.allocation_amount - exp_sh * consistent_imp) <= max(2.0, consistent_imp * 0.05):
                        inv.allocation_price = consistent_imp
                        inv.shares_allocated = float(exp_sh)
                elif (
                    inv.allocation_price is not None
                    and inv.shares_allocated is not None
                    and inv.allocation_amount is not None
                    and inv.allocation_amount > consistent_imp * 10
                    and abs(inv.shares_allocated * inv.allocation_price - inv.allocation_amount)
                    > max(5.0, inv.allocation_amount * 0.005)
                    and abs(inv.shares_allocated * consistent_imp - inv.allocation_amount)
                    <= max(2.0, inv.allocation_amount * 0.001)
                ):
                    inv.allocation_price = consistent_imp

    ratios = [
        round(inv.allocation_amount / inv.shares_allocated, 2)
        for inv in res.investors
        if inv.allocation_price is None
        and inv.shares_allocated
        and inv.shares_allocated > 0
        and inv.allocation_amount
        and inv.allocation_amount > inv.shares_allocated
    ]
    ratios = [r for r in ratios if r >= 5.0]
    if not ratios:
        ratios = [
            inv.allocation_price
            for inv in res.investors
            if inv.allocation_price is not None and inv.allocation_price >= 5.0
        ]
    if ratios:
        ratios.sort()
        med_px = ratios[len(ratios) // 2]
        for inv in res.investors:
            if inv.allocation_price is None:
                inv.allocation_price = med_px
    else:
        med_px = None

    for inv in res.investors:
        # Recover allocation_price when it landed in allocation_amount (e.g. SRM: sh=905100, px=None, amt=210)
        if (
            inv.allocation_price is None
            and inv.allocation_amount is not None
            and inv.shares_allocated is not None
            and inv.allocation_amount < inv.shares_allocated
            and 1.0 <= inv.allocation_amount <= 10000.0
        ):
            inv.allocation_price = inv.allocation_amount
            inv.allocation_amount = round(inv.shares_allocated * inv.allocation_price, 2)

        # Guard against swapped shares_allocated & allocation_price (e.g. sh=148, px=79588)
        if (
            med_px is not None
            and inv.allocation_price is not None
            and (inv.allocation_price > med_px * 3 or inv.allocation_price > 10000)
        ):
            if inv.shares_allocated is not None and abs(inv.shares_allocated - med_px) < 1e-3:
                inv.shares_allocated = inv.allocation_price
                inv.allocation_price = med_px
            elif inv.allocation_amount is not None and inv.allocation_amount > med_px * 10:
                inv.shares_allocated = float(round(inv.allocation_amount / med_px))
                inv.allocation_price = med_px

        # Recover shares_allocated from exact amount / price when OCR dropped digits/commas
        # (e.g. 12.324 -> 1,232,400; 648.0 -> 648,186; 2.37 -> 136,794; 570.0*570.0 -> 263,146)
        sh = inv.shares_allocated
        if (
            sh is not None
            and inv.allocation_price
            and inv.allocation_price >= 5.0
            and inv.allocation_amount
            and inv.allocation_amount > inv.allocation_price * 10
        ):
            expected_sh = round(inv.allocation_amount / inv.allocation_price)
            if (
                expected_sh > sh * 1.5
                and abs(inv.allocation_amount - expected_sh * inv.allocation_price) <= max(2.0, inv.allocation_price * 0.05)
            ):
                is_fractional_sh = abs(sh - round(sh)) > 1e-6
                sh_prefix = str(int(round(sh)))
                is_prefix_trunc = len(sh_prefix) >= 3 and str(expected_sh).startswith(sh_prefix)
                is_price_dup = abs(sh - inv.allocation_price) < 1e-3
                is_sr_or_tiny = sh <= 500 and expected_sh > sh * 10 and abs(inv.allocation_amount - expected_sh * inv.allocation_price) <= 1.0
                if is_fractional_sh or is_prefix_trunc or is_price_dup or is_sr_or_tiny:
                    inv.shares_allocated = float(expected_sh)
                    inv.allocation_amount = round(expected_sh * inv.allocation_price, 2)
            elif (
                sh > expected_sh * 1.5
                and abs(inv.allocation_amount - expected_sh * inv.allocation_price) <= max(2.0, inv.allocation_price * 0.05)
                and str(int(round(sh))).startswith(str(expected_sh))
                and not (
                    eff_total
                    and eff_total > 0
                    and inv.percentage_of_anchor_portion is not None
                    and abs(sh - eff_total * inv.percentage_of_anchor_portion / 100.0) <= max(1000.0, sh * 0.02)
                )
            ):
                inv.shares_allocated = float(expected_sh)
                inv.allocation_amount = round(expected_sh * inv.allocation_price, 2)
            elif (
                (abs(sh - inv.allocation_price) < 1e-3 or sh <= 100)
                and inv.allocation_amount > inv.allocation_price * 10
            ):
                # When shares column held price/sr_no/pct and amount column actually held shares (e.g. VVIP, Forge Auto)
                inv.shares_allocated = inv.allocation_amount
                inv.allocation_amount = round(inv.shares_allocated * inv.allocation_price, 2)

        # Fix OCR comma-as-dot in shares_allocated when amount is missing (e.g. 326.718 -> 326718)
        sh = inv.shares_allocated
        if sh is not None and abs(sh - round(sh)) > 1e-6 and abs(sh * 1000 - round(sh * 1000)) < 1e-4:
            scaled_sh = float(round(sh * 1000))
            if inv.allocation_price and inv.allocation_amount:
                expected = scaled_sh * inv.allocation_price
                if (
                    abs(inv.allocation_amount - expected) / max(expected, 1.0) < 0.02
                    or inv.allocation_amount < scaled_sh
                ):
                    inv.shares_allocated = scaled_sh
                    inv.allocation_amount = round(expected, 2)
            elif inv.allocation_price:
                inv.shares_allocated = scaled_sh

        if inv.shares_allocated is None and inv.allocation_price and inv.allocation_amount:
            inv.shares_allocated = float(round(inv.allocation_amount / inv.allocation_price))

        if (
            inv.allocation_price
            and inv.shares_allocated
            and (inv.allocation_amount is None or inv.allocation_amount <= inv.shares_allocated)
        ):
            inv.allocation_amount = round(inv.shares_allocated * inv.allocation_price, 2)

        # Recover shares when percentage digits were concatenated onto shares (e.g. Accent Microcell: 715000 + 44800)
        if (
            eff_total
            and eff_total > 0
            and inv.shares_allocated is not None
            and inv.shares_allocated > eff_total
            and inv.percentage_of_anchor_portion is not None
            and 0.0 < inv.percentage_of_anchor_portion <= 100.0
        ):
            expected_from_pct = eff_total * inv.percentage_of_anchor_portion / 100.0
            sh_str = str(int(round(inv.shares_allocated)))
            exp_len = len(str(int(round(expected_from_pct))))
            if 1 <= exp_len < len(sh_str):
                prefix_sh = float(sh_str[:exp_len])
                if abs(prefix_sh - expected_from_pct) <= max(50.0, expected_from_pct * 0.02):
                    inv.shares_allocated = prefix_sh
                    if inv.allocation_price:
                        inv.allocation_amount = round(prefix_sh * inv.allocation_price, 2)

        # Recover when shares landed in allocation_amount and extractor divided shares by price (e.g. Comrade, Trident)
        if (
            eff_total
            and eff_total > 0
            and inv.percentage_of_anchor_portion is not None
            and 0.0 < inv.percentage_of_anchor_portion <= 100.0
            and inv.allocation_price
            and inv.allocation_price >= 5.0
            and inv.allocation_amount is not None
            and inv.shares_allocated is not None
        ):
            expected_from_pct = eff_total * inv.percentage_of_anchor_portion / 100.0
            if (
                abs(inv.allocation_amount - expected_from_pct) <= max(50.0, expected_from_pct * 0.02)
                and abs(inv.shares_allocated - expected_from_pct) > max(50.0, expected_from_pct * 0.10)
            ):
                inv.shares_allocated = float(round(inv.allocation_amount))
                inv.allocation_amount = round(inv.shares_allocated * inv.allocation_price, 2)
            elif (
                abs(inv.shares_allocated - expected_from_pct) > max(50.0, expected_from_pct * 0.10)
                and abs((inv.shares_allocated * 1000.0 / inv.allocation_price) - expected_from_pct) <= max(50.0, expected_from_pct * 0.01)
            ):
                # Recover when truncated amount (x1000) landed in shares_allocated (e.g. Vinsys: 10240 -> 10240000 / 128 = 80000)
                inv.shares_allocated = float(round(inv.shares_allocated * 1000.0 / inv.allocation_price))
                inv.allocation_amount = round(inv.shares_allocated * inv.allocation_price, 2)

    # Drop duplicate sub-scheme rows (sr_no=None) when removing them makes sum(shares) == eff_total (e.g. Avalon)
    if eff_total and eff_total > 0 and len(res.investors) > 1:
        total_sh = sum((inv.shares_allocated or 0.0) for inv in res.investors)
        excess = total_sh - eff_total
        if excess > 0:
            for idx in range(1, len(res.investors)):
                cur = res.investors[idx]
                prev = res.investors[idx - 1]
                if (
                    cur.sr_no is None
                    and prev.sr_no is not None
                    and cur.shares_allocated is not None
                    and prev.shares_allocated is not None
                    and cur.shares_allocated < prev.shares_allocated
                    and abs(cur.shares_allocated - excess) <= max(5.0, eff_total * 0.001)
                ):
                    res.investors.pop(idx)
                    break

    # Repair shifted/leaked allocation_amount when shares & consistent price are verified
    if all_implied and agree >= max(2, int(len(all_implied) * 0.5)):
        sum_sh_all = sum((inv.shares_allocated or 0.0) for inv in res.investors)
        total_verified = bool(
            res.table_total_shares
            and res.table_total_shares > 0
            and abs(sum_sh_all - res.table_total_shares) <= max(5.0, res.table_total_shares * 0.005)
        )
        amt_counts: dict[float, int] = {}
        for inv in res.investors:
            if inv.allocation_amount is not None:
                amt_counts[inv.allocation_amount] = amt_counts.get(inv.allocation_amount, 0) + 1
        for inv in res.investors:
            if (
                inv.shares_allocated is not None
                and inv.shares_allocated >= 100
                and inv.allocation_price is not None
                and abs(inv.allocation_price - consistent_imp) / consistent_imp <= 0.02
                and inv.allocation_amount is not None
            ):
                exp = inv.shares_allocated * inv.allocation_price
                if abs(exp - inv.allocation_amount) > max(5.0, inv.allocation_amount * 0.005):
                    pct_verified = bool(
                        eff_total
                        and eff_total > 0
                        and inv.percentage_of_anchor_portion is not None
                        and abs(inv.shares_allocated - eff_total * inv.percentage_of_anchor_portion / 100.0)
                        <= max(1000.0, inv.shares_allocated * 0.02)
                        and str(int(round(exp))).startswith(str(int(round(inv.allocation_amount)))[:5])
                    )
                    if total_verified or amt_counts.get(inv.allocation_amount, 0) > 1 or pct_verified:
                        inv.allocation_amount = round(exp, 2)

    for inv in res.investors:

        cleaned_name = segment_concatenated_words(_clean_investor_name(inv.investor_name))
        if cleaned_name and cleaned_name != inv.investor_name:
            inv.investor_name = cleaned_name
            inv.normalized_investor_name = normalize_investor_name(cleaned_name)

    tot_sh_for_pct = res.table_total_shares or sum(
        (inv.shares_allocated or 0.0) for inv in res.investors
    )
    if tot_sh_for_pct and tot_sh_for_pct > 0:
        for inv in res.investors:
            if inv.percentage_of_anchor_portion is None and inv.shares_allocated:
                inv.percentage_of_anchor_portion = round(
                    (inv.shares_allocated / tot_sh_for_pct) * 100.0, 2
                )
    return res


def _repair_sandwiched_sr_nos(res: TableExtractionResult) -> TableExtractionResult:
    """Repair single-row OCR sr_no glitches at row 1 or strictly sandwiched between (N-1) and (N+1)."""
    invs = res.investors
    if len(invs) >= 2 and invs[0].sr_no is None and invs[1].sr_no == 2:
        invs[0].sr_no = 1
    for i in range(1, len(invs) - 1):
        prev_sr = invs[i - 1].sr_no
        nxt_sr = invs[i + 1].sr_no
        if (
            prev_sr is not None
            and nxt_sr is not None
            and nxt_sr == prev_sr + 2
            and invs[i].sr_no != prev_sr + 1
        ):
            invs[i].sr_no = prev_sr + 1
    return res


def _merge_split_rows(
    res: TableExtractionResult,
    reported_total: Optional[float] = None,
) -> TableExtractionResult:
    """Merge consecutive 2-line OCR rows split into (sr_no=None, sr_no=N) with identical shares."""
    if len(res.investors) < 2:
        return res
    rep = res.table_total_shares or reported_total
    if rep and rep > 0:
        cur_sum = sum(inv.shares_allocated or 0.0 for inv in res.investors)
        # Never merge rows if current sum already matches reported total (avoids deleting valid equal-share rows)
        if abs(cur_sum - rep) / rep <= 0.005:
            return res
    merged: list[AnchorInvestorEntry] = []
    i = 0
    while i < len(res.investors):
        cur = res.investors[i]
        if (
            i + 1 < len(res.investors)
            and cur.sr_no is None
            and res.investors[i + 1].sr_no is not None
            and not (i == 0 and res.investors[i + 1].sr_no == 2)
            and cur.shares_allocated is not None
            and res.investors[i + 1].shares_allocated is not None
            and abs(cur.shares_allocated - res.investors[i + 1].shares_allocated) < 1e-3
        ):
            nxt = res.investors[i + 1]
            combined_name = f"{cur.investor_name} {nxt.investor_name}".strip()
            merged.append(
                AnchorInvestorEntry(
                    ipo_id=nxt.ipo_id,
                    sr_no=nxt.sr_no,
                    investor_name=combined_name,
                    normalized_investor_name=normalize_investor_name(combined_name),
                    shares_allocated=nxt.shares_allocated,
                    allocation_price=nxt.allocation_price or cur.allocation_price,
                    allocation_amount=nxt.allocation_amount or cur.allocation_amount,
                    percentage_of_anchor_portion=nxt.percentage_of_anchor_portion
                    if nxt.percentage_of_anchor_portion is not None
                    else cur.percentage_of_anchor_portion,
                    anchor_bidding_date=nxt.anchor_bidding_date or cur.anchor_bidding_date,
                    source=nxt.source,
                    source_url=nxt.source_url,
                    document_date=nxt.document_date or cur.document_date,
                )
            )
            i += 2
            continue
        merged.append(cur)
        i += 1
    res.investors = merged
    return res


def _extract_with_word_coords(
    pdf_path: Path,
    cand: AnchorDocumentCandidate,
    analysis: AnchorDocumentAnalysis,
    *,
    max_pages: int = 40,
) -> TableExtractionResult:
    """Extract multi-line Anchor Investor rows using X-Y word coordinates."""
    res = TableExtractionResult(extraction_method="word_coords")
    doc = pymupdf.open(str(pdf_path))
    repeated_lines = _find_repeated_page_lines(analysis.pages_text)
    col_bounds: Optional[list[tuple[str, float, float]]] = None
    in_table = False
    stop_all = False

    def _group_y_lines(words: list[tuple]) -> list[list[tuple]]:
        if not words:
            return []
        sorted_w = sorted(words, key=lambda w: (round(w[1], 1), w[0]))
        lines: list[list[tuple]] = []
        cur: list[tuple] = [sorted_w[0]]
        cur_y = sorted_w[0][1]
        for w in sorted_w[1:]:
            if abs(w[1] - cur_y) <= 4.5:
                cur.append(w)
            else:
                lines.append(sorted(cur, key=lambda x: x[0]))
                cur = [w]
                cur_y = w[1]
        if cur:
            lines.append(sorted(cur, key=lambda x: x[0]))
        return lines

    def _learn_col_bounds(hdr_words: list[tuple]) -> Optional[list[tuple[str, float, float]]]:
        anchors: dict[str, float] = {}
        for x0, _, x1, _, txt, *_ in hdr_words:
            low = txt.lower()
            cx = (x0 + x1) / 2.0
            if low in ("sr.", "sr", "s.", "sl.", "sl") and "sr_no" not in anchors:
                anchors["sr_no"] = cx
            elif ("investor" in low or low == "name") and "investor_name" not in anchors:
                anchors["investor_name"] = cx
            elif ("shares" in low or "equity" in low) and "shares" not in anchors:
                anchors["shares"] = cx
            elif ("%" in low or "portion" in low or "percent" in low) and "pct" not in anchors:
                anchors["pct"] = cx
            elif ("price" in low or "bid" in low) and "price" not in anchors:
                anchors["price"] = cx
            elif ("amount" in low or "total" in low) and "amount" not in anchors and cx > anchors.get("shares", 0):
                anchors["amount"] = cx
        if "investor_name" not in anchors or ("shares" not in anchors and "amount" not in anchors):
            return None
        ordered = sorted(anchors.items(), key=lambda kv: kv[1])
        bounds: list[tuple[str, float, float]] = []
        for idx, (col, cx) in enumerate(ordered):
            left = 0.0 if idx == 0 else (ordered[idx - 1][1] + cx) / 2.0
            right = 1e6 if idx == len(ordered) - 1 else (cx + ordered[idx + 1][1]) / 2.0
            if col == "sr_no" and idx + 1 < len(ordered):
                right = min(right, cx + 35.0)
                if ordered[idx + 1][0] == "investor_name":
                    pass
            bounds.append((col, left, right))
        # Ensure investor_name gets full space between sr_no right-edge and shares left-edge
        for idx, (col, left, right) in enumerate(bounds):
            if col == "sr_no" and idx + 1 < len(bounds) and bounds[idx + 1][0] == "investor_name":
                bounds[idx + 1] = ("investor_name", right, bounds[idx + 1][2])
        return bounds

    def _assign_col(cx: float, bounds: list[tuple[str, float, float]]) -> str:
        for col, left, right in bounds:
            if left <= cx < right:
                return col
        return bounds[-1][0]

    pending_sr: Optional[int] = None
    pending_name: list[str] = []
    pending_nums: dict[str, list[str]] = {"shares": [], "pct": [], "price": [], "amount": []}

    def _flush_pending() -> None:
        nonlocal pending_sr, pending_name, pending_nums
        raw_name = re.sub(r"\s+", " ", " ".join(pending_name)).strip()
        sr_val = pending_sr
        sh = to_float("".join(pending_nums["shares"])) if pending_nums["shares"] else None
        pct = _parse_pct(" ".join(pending_nums["pct"])) if pending_nums["pct"] else None
        px = to_float("".join(pending_nums["price"])) if pending_nums["price"] else analysis.anchor_allocation_price
        amt = to_float("".join(pending_nums["amount"])) if pending_nums["amount"] else None
        pending_sr = None
        pending_name = []
        pending_nums = {"shares": [], "pct": [], "price": [], "amount": []}

        if not raw_name or len(raw_name) < 2 or _NOISE_ROW_RE.search(raw_name):
            return
        if sh is None and amt is None:
            return
        res.investors.append(
            AnchorInvestorEntry(
                ipo_id=cand.ipo_id,
                sr_no=sr_val,
                investor_name=segment_concatenated_words(raw_name),
                normalized_investor_name=normalize_investor_name(raw_name),
                shares_allocated=sh,
                allocation_price=px or analysis.anchor_allocation_price,
                allocation_amount=amt,
                percentage_of_anchor_portion=pct,
                anchor_bidding_date=analysis.anchor_bidding_date,
                source=cand.source,
                source_url=cand.url,
                document_date=analysis.document_date or cand.document_date,
            )
        )

    try:
        for page_idx in range(min(len(doc), max_pages)):
            if stop_all:
                break
            words = doc[page_idx].get_text("words")
            y_lines = _group_y_lines(words)
            i = 0
            while i < len(y_lines):
                line_words = y_lines[i]
                line_txt = re.sub(r"\s+", " ", " ".join(w[4] for w in line_words)).strip()
                low = line_txt.lower()
                i += 1
                if not line_txt or low in repeated_lines or _NOISE_ROW_RE.search(line_txt):
                    continue
                if in_table and _SUBTABLE_STOP_RE.search(line_txt):
                    _flush_pending()
                    stop_all = True
                    break

                if not in_table or col_bounds is None:
                    if ("name of" in low and "anchor" in low) or ("sr" in low and "equity shares" in low) or ("investor" in low and "shares" in low):
                        hdr_block = list(line_words)
                        while i < len(y_lines) and len(hdr_block) < 80:
                            nxt_txt = " ".join(w[4] for w in y_lines[i]).lower()
                            if _SR_NO_RE.match(y_lines[i][0][4]) or _SR_PREFIX_RE.match(nxt_txt):
                                break
                            if any(k in nxt_txt for k in ("allocated", "portion", "bid price", "amount", "equity share")):
                                hdr_block.extend(y_lines[i])
                                i += 1
                            else:
                                break
                        learned = _learn_col_bounds(hdr_block)
                        if learned:
                            col_bounds = learned
                            in_table = True
                            res.table_found = True
                    continue

                if _is_header_like([line_txt]):
                    continue

                if _TOTAL_ROW_RE.match(line_txt):
                    _flush_pending()
                    res.found_total_row = True
                    nums = [
                        to_float(t)
                        for t in _NUM_TOKEN_RE.findall(line_txt)
                        if not t.endswith("%") and to_float(t) is not None
                    ]
                    nums = [n for n in nums if n is not None and n >= 100]
                    if len(nums) >= 2:
                        res.table_total_shares = min(nums[0], nums[-1])
                        res.table_total_amount = max(nums[0], nums[-1])
                    elif len(nums) == 1:
                        res.table_total_shares = nums[0]
                    stop_all = True
                    break

                buckets: dict[str, list[str]] = {
                    "sr_no": [],
                    "investor_name": [],
                    "shares": [],
                    "pct": [],
                    "price": [],
                    "amount": [],
                }
                for x0, _, x1, _, txt, *_ in line_words:
                    col = _assign_col((x0 + x1) / 2.0, col_bounds)
                    buckets[col].append(txt)

                sr_txt = " ".join(buckets["sr_no"]).strip()
                m_sr = _SR_NO_RE.match(sr_txt)
                has_nums = bool(buckets["shares"] or buckets["amount"])
                if m_sr or (has_nums and (pending_nums["shares"] or pending_nums["amount"])):
                    _flush_pending()
                if m_sr:
                    pending_sr = int(m_sr.group(1))
                if buckets["investor_name"]:
                    pending_name.extend(buckets["investor_name"])
                for k in ("shares", "pct", "price", "amount"):
                    if buckets[k]:
                        pending_nums[k].extend(buckets[k])
        _flush_pending()
    finally:
        doc.close()

    return res


def _extraction_quality_key(
    res: TableExtractionResult,
    analysis: AnchorDocumentAnalysis,
) -> tuple[int, int, int, int, float, int]:
    """Rank extraction candidates by validation-readiness (total match, row math, sr_no, count)."""
    if not res.investors:
        return (0, 0, 0, 0, -1e9, 0)
    rep = res.table_total_shares or analysis.total_anchor_shares
    total_sh = sum(inv.shares_allocated or 0.0 for inv in res.investors)
    if rep and rep > 0:
        rel_err = abs(total_sh - rep) / rep
        exact_match = 1 if rel_err <= 0.005 else 0
    else:
        rel_err = 0.5
        exact_match = 0

    math_bad = 0
    for inv in res.investors:
        sh, px, amt = inv.shares_allocated, inv.allocation_price, inv.allocation_amount
        if sh is None or px is None or amt is None:
            math_bad += 1
        elif amt > 0:
            exp = sh * px
            if abs(exp - amt) > max(5.0, exp * 0.005):
                math_bad += 1
    math_ok = 1 if math_bad == 0 else 0

    sr_nos = [inv.sr_no for inv in res.investors if inv.sr_no is not None]
    no_dups = 1 if len(sr_nos) == len(set(sr_nos)) else 0
    clean_names = 0 if any(_is_bad_investor_name(inv.investor_name) for inv in res.investors) else 1
    has_total = 1 if (res.found_total_row or (rep is not None and rep > 0)) else 0
    return (exact_match, math_ok, clean_names, no_dups, has_total, -rel_err, len(res.investors))


def _is_clean_pass(res: Optional[TableExtractionResult], analysis: AnchorDocumentAnalysis) -> bool:
    if res is None or not res.investors:
        return False
    key = _extraction_quality_key(res, analysis)
    # exact_match == 1, math_ok == 1, clean_names == 1, no_dups == 1, has_total == 1
    return key[0] == 1 and key[1] == 1 and key[2] == 1 and key[3] == 1 and key[4] == 1


def extract_anchor_table(
    pdf_path: Path,
    cand: AnchorDocumentCandidate,
    analysis: AnchorDocumentAnalysis,
    *,
    max_pages: int = 40,
) -> TableExtractionResult:
    """Extract complete multi-page Anchor Investor table with validation-driven auto-retry."""
    best_res: Optional[TableExtractionResult] = None

    def _consider(raw_res: TableExtractionResult) -> bool:
        nonlocal best_res
        if not raw_res.investors:
            return False
        processed = _repair_sandwiched_sr_nos(
            _merge_split_rows(
                _fill_missing_price_and_amount(raw_res, ref_total_shares=analysis.total_anchor_shares),
                reported_total=analysis.total_anchor_shares,
            )
        )
        if best_res is None or _extraction_quality_key(processed, analysis) > _extraction_quality_key(best_res, analysis):
            best_res = processed
        return _is_clean_pass(best_res, analysis)

    if not analysis.is_scanned:
        res = _extract_with_pymupdf_tables(pdf_path, cand, analysis, max_pages=max_pages)
        if _consider(res):
            return best_res  # type: ignore[return-value]

        coord_res = _extract_with_word_coords(pdf_path, cand, analysis, max_pages=max_pages)
        if _consider(coord_res):
            return best_res  # type: ignore[return-value]

    if any(analysis.pages_tsv):
        tsv_res = _extract_from_tsv_tables(cand, analysis, pdf_path=pdf_path)
        if _consider(tsv_res):
            return best_res  # type: ignore[return-value]
        if _consider(_extract_from_tsv_tables(cand, analysis, pdf_path=None)):
            return best_res  # type: ignore[return-value]

    # Fallback to line-based extraction
    line_res = _extract_from_text_lines(cand, analysis)
    if _consider(line_res):
        return best_res  # type: ignore[return-value]

    if _is_clean_pass(best_res, analysis):
        return best_res  # type: ignore[return-value]

    # Final fallback: PDF with a garbled pre-embedded OCR layer (digital extractors returned 0 rows or failed exact total)
    if not analysis.is_scanned and pdf_path.exists():
        import tempfile
        from .utils import extract_page_with_ocr

        doc = pymupdf.open(str(pdf_path))
        try:
            n_pages = min(len(doc), max_pages, 6 if best_res is not None else 15)
        finally:
            doc.close()
        if n_pages > 0:
            tsv_pages: list[list[dict]] = []
            with tempfile.TemporaryDirectory() as tmp_str:
                tmp_dir = Path(tmp_str)
                for pi in range(n_pages):
                    _, tsv_words = extract_page_with_ocr(pdf_path, pi + 1, tmp_dir)
                    tsv_pages.append(tsv_words)
            analysis.pages_tsv = tsv_pages
            if any(tsv_pages):
                tsv_res = _extract_from_tsv_tables(cand, analysis, pdf_path=pdf_path)
                _consider(tsv_res)

    return best_res if best_res is not None else line_res
