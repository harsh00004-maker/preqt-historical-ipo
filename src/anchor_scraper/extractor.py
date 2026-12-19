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
from .normalizer import normalize_investor_name
from .utils import to_float

log = logging.getLogger(__name__)

_SUBTABLE_STOP_RE = re.compile(
    r"scheme[\s\-]*wise\s+detail|mutual\s+fund\s+scheme|out\s+of\s+the\s+total\s+allocation",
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

    # Skip subtotal/header noise
    if _TOTAL_ROW_RE.match(raw_name) or _is_header_like(cells):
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
        )
        return True

    for page_txt in analysis.pages_text:
        if stop_all:
            break
        for raw_line in page_txt.splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip()
            if not line:
                continue
            low = line.lower()

            if in_table and _SUBTABLE_STOP_RE.search(line):
                stop_all = True
                break

            if not in_table:
                if ("name of" in low and "anchor" in low) or (
                    "sr." in low and "equity shares" in low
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
        elif ("name" in tl or "investor" in tl) and "portion" not in tl and "percentage" not in tl:
            anchors.setdefault("investor_name", cx)
        elif ("share" in tl or "equity" in tl) and "price" not in tl:
            anchors.setdefault("shares", cx)
        elif "amount" in tl and cx > anchors.get("shares", 0) + 100:
            anchors.setdefault("amount", cx)
        elif "%" in tl or "portion" in tl or "percentage" in tl:
            anchors.setdefault("pct", cx)
        elif "bid" in tl or "price" in tl:
            anchors.setdefault("price", cx)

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
        raw_name = " ".join(cur_name).strip()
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
            if ("name" in low and "anchor" in low) or ("sr" in low and "shares" in low) or (
                "name of the mutual fund scheme" in low
            ):
                if "mutual fund scheme" in low or "name of scheme" in low:
                    if in_table:
                        _flush_row()
                        stop_all = True
                        break
                band_words = list(line_words)
                for b in range(1, 4):
                    if idx - b >= 0:
                        prev_txt = " ".join(w["text"] for w in vis_lines[idx - b]).lower()
                        if any(
                            k in prev_txt
                            for k in ("percentage", "bid", "price", "amount", "no.of", "no. of", "sr.", "equity", "shares")
                        ):
                            band_words.extend(vis_lines[idx - b])
                        else:
                            break
                for j in range(1, 4):
                    if idx + j < len(vis_lines):
                        nxt_txt = " ".join(w["text"] for w in vis_lines[idx + j]).lower()
                        if any(k in nxt_txt for k in ("allocated", "portion", "price", "share", "each)", "amount")):
                            band_words.extend(vis_lines[idx + j])
                            idx += 1
                        else:
                            break
                learned = _learn_tsv_columns(band_words)
                if len(learned) >= 3:
                    col_centers = learned
                    in_table = True
                    res.table_found = True
                    # Refine column ranges using detected PDF grid lines if available
                    if pdf_path and page_idx < len(doc_grids):
                        xb, _ = doc_grids[page_idx]
                        if len(xb) >= len(learned) + 1:
                            ranges: list[tuple[str, int, int]] = []
                            for cname, cx in learned:
                                for xi in range(len(xb) - 1):
                                    if xb[xi] <= cx <= xb[xi + 1]:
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
            if pdf_path and page_idx < len(doc_grids) and idx > 0:
                _, yb = doc_grids[page_idx]
                if len(yb) >= 5:
                    prev_y = min(w["top"] + w["height"] // 2 for w in vis_lines[idx - 1])
                    cur_y_mid = min(w["top"] + w["height"] // 2 for w in line_words)
                    if any(prev_y < gy < cur_y_mid for gy in yb):
                        _flush_row()

            if _TOTAL_ROW_RE.match(low) or "total" == line_words[0]["text"].lower():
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
            # Start new row on explicit Sr. No., or if a new numeric shares/amount arrives when current row already has one
            has_new_sh = bool(sh_txt and to_float(sh_txt.split()[0]) is not None)
            has_new_amt = bool(amt_txt and to_float(amt_txt.split()[0]) is not None)
            if m_sr or (
                (cur_shares is not None and has_new_sh)
                or (cur_amount is not None and has_new_amt)
            ):
                _flush_row()
                if m_sr:
                    cur_sr = int(m_sr.group(1))

            if name_txt:
                cur_name.append(name_txt)
            if sh_txt and cur_shares is None:
                v = to_float(sh_txt.split()[0])
                if v is not None and v >= 10:
                    cur_shares = v
            if amt_txt and cur_amount is None:
                v = to_float(amt_txt.split()[0])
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


def _fill_missing_price_and_amount(res: TableExtractionResult) -> TableExtractionResult:
    """Infer missing allocation_price from median(amount/shares) and missing allocation_amount from shares*price."""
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
    if ratios:
        ratios.sort()
        med_px = ratios[len(ratios) // 2]
        for inv in res.investors:
            if inv.allocation_price is None:
                inv.allocation_price = med_px
    for inv in res.investors:
        if (
            inv.allocation_price
            and inv.shares_allocated
            and (inv.allocation_amount is None or inv.allocation_amount < inv.shares_allocated)
        ):
            inv.allocation_amount = round(inv.shares_allocated * inv.allocation_price, 2)
    return res


def extract_anchor_table(
    pdf_path: Path,
    cand: AnchorDocumentCandidate,
    analysis: AnchorDocumentAnalysis,
    *,
    max_pages: int = 40,
) -> TableExtractionResult:
    """Extract complete multi-page Anchor Investor table from PDF."""
    if not analysis.is_scanned:
        res = _extract_with_pymupdf_tables(pdf_path, cand, analysis, max_pages=max_pages)
        if res.investors:
            return _fill_missing_price_and_amount(res)

    if any(analysis.pages_tsv):
        tsv_res = _extract_from_tsv_tables(cand, analysis, pdf_path=pdf_path)
        if tsv_res.investors:
            return _fill_missing_price_and_amount(tsv_res)

    # Fallback to line-based extraction
    return _extract_from_text_lines(cand, analysis)
