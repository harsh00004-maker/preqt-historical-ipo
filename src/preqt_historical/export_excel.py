"""Export canonical year IPO JSON records to a formatted Excel workbook."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .config import load_settings
from .models import IpoRecord
from .storage import load_records_from_json

_CR = 1e7


def _val(slot: Any) -> Any:
    return getattr(slot, "value", None) if slot is not None else None


def _money_cr(slot: Any) -> Optional[float]:
    m = _val(slot)
    if m is None:
        return None
    amt = getattr(m, "amount", None)
    return round(float(amt) / _CR, 2) if amt is not None else None


def _float_extra(extras: dict[str, str], key: str) -> Optional[float]:
    v = extras.get(key)
    if v is None or v == "":
        return None
    try:
        return round(float(v), 2)
    except ValueError:
        return None


def _join_list(val: Any) -> str:
    if not val:
        return ""
    if isinstance(val, list):
        return ", ".join(str(x) for x in val if x)
    return str(val)


def _style_header(ws: Any, headers: list[str]) -> None:
    fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    font = Font(color="FFFFFF", bold=True, size=11)
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"


def _auto_width(ws: Any, max_w: int = 42) -> None:
    for col in ws.columns:
        col_letter = get_column_letter(col[0].column)
        best = 10
        for cell in col[:100]:
            val = str(cell.value or "")
            if len(val) > best:
                best = len(val)
        ws.column_dimensions[col_letter].width = min(best + 3, max_w)


def export_year_excel(year: int = 2025, out_path: Optional[Path] = None) -> Path:
    settings = load_settings()
    records: list[IpoRecord] = load_records_from_json(settings.json_out_dir, year=year)
    records.sort(key=lambda r: (_val(r.open_date) or "", r.company_name))

    if out_path is None:
        out_path = Path("data") / f"preqt_ipo_{year}.xlsx"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()

    # --- Sheet 1: IPO Master ---
    ws_master = wb.active
    ws_master.title = f"IPO Master ({year})"
    master_headers = [
        "IPO ID",
        "Company Name",
        "Board Type",
        "Status",
        "Issue Type",
        "Sale Type",
        "ISIN",
        "Exchange Symbol",
        "Listed At",
        "Open Date",
        "Close Date",
        "Allotment Date",
        "Credit Date",
        "Listing Date",
        "Face Value (Rs)",
        "Price Band Low (Rs)",
        "Price Band High (Rs)",
        "Final Issue Price (Rs)",
        "Lot Size",
        "Listing Open Price (Rs)",
        "Listing Day Close (Rs)",
        "Listing Pop (%)",
        "Listing Gain (%)",
        "Issue Size (Cr)",
        "Fresh Issue (Cr)",
        "OFS (Cr)",
        "Revenue (Cr)",
        "PAT (Cr)",
        "EBITDA (Cr)",
        "Net Worth (Cr)",
        "PAT Margin (%)",
        "ROE (%)",
        "ROCE (%)",
        "P/E Ratio",
        "Industry",
        "Company About",
        "Company Website",
        "Registrar",
        "Lead Managers",
        "Promoters",
        "RHP / Document URL",
        "Detail URL",
    ]
    _style_header(ws_master, master_headers)

    fin_rows_count = 0
    ws_fin = wb.create_sheet(title=f"Financials ({year})")
    _style_header(
        ws_fin,
        ["IPO ID", "Company Name", "Board Type", "Period", "Metric", "Value (Cr)", "Value (Rs)", "Raw"],
    )

    for rec in records:
        ex = rec.extras or {}
        issue_px = _val(rec.issue_price_final)
        open_px = _val(rec.listing_price)
        pop_pct = (
            round(((open_px - issue_px) / issue_px) * 100.0, 2)
            if issue_px and open_px and issue_px > 0
            else None
        )
        docs = _val(rec.documents) or []
        doc_url = docs[0].url if docs else ""

        ws_master.append([
            rec.ipo_id,
            rec.company_name,
            rec.board_type.value if hasattr(rec.board_type, "value") else str(rec.board_type),
            getattr(_val(rec.status), "value", _val(rec.status)) or "",
            getattr(_val(rec.issue_type), "value", _val(rec.issue_type)) or "",
            ex.get("sale_type") or "",
            rec.isin or "",
            rec.exchange_symbol or "",
            _join_list(_val(rec.listed_at)),
            _val(rec.open_date) or "",
            _val(rec.close_date) or "",
            _val(rec.allotment_date) or "",
            _val(rec.credit_date) or "",
            _val(rec.listing_date) or "",
            _val(rec.face_value),
            _val(rec.price_band_low),
            _val(rec.price_band_high),
            issue_px,
            _val(rec.lot_size),
            open_px,
            _val(rec.listing_day_close),
            pop_pct,
            _val(rec.listing_gain_pct),
            _money_cr(rec.issue_size_total),
            _money_cr(rec.fresh_issue_size),
            _money_cr(rec.offer_for_sale_size),
            _float_extra(ex, "revenue_in_cr"),
            _float_extra(ex, "pat_in_cr"),
            _float_extra(ex, "ebitda_in_cr"),
            _float_extra(ex, "net_worth_in_cr"),
            _float_extra(ex, "pat_margin"),
            _float_extra(ex, "roe"),
            _float_extra(ex, "roce"),
            _float_extra(ex, "pe_ratio"),
            _val(rec.industry) or "",
            _val(rec.company_about) or "",
            _val(rec.company_website) or "",
            _val(rec.registrar) or "",
            _join_list(_val(rec.lead_managers)),
            _join_list(_val(rec.promoters)),
            doc_url,
            rec.detail_url or "",
        ])

        for frow in _val(rec.financials) or []:
            val_rs = frow.value
            val_cr = round(val_rs / _CR, 2) if val_rs is not None else None
            ws_fin.append([
                rec.ipo_id,
                rec.company_name,
                rec.board_type.value if hasattr(rec.board_type, "value") else str(rec.board_type),
                frow.period,
                frow.metric,
                val_cr,
                val_rs,
                frow.raw or "",
            ])
            fin_rows_count += 1

    _auto_width(ws_master)
    _auto_width(ws_fin)

    # --- Sheet 3: Summary & Coverage ---
    ws_sum = wb.create_sheet(title="Summary & Coverage")
    _style_header(ws_sum, ["Metric / Field", "Count", "Total", "Coverage (%)"])
    total = len(records)
    mainboard = sum(1 for r in records if str(getattr(r.board_type, "value", r.board_type)) == "mainboard")
    sme = sum(1 for r in records if str(getattr(r.board_type, "value", r.board_type)) == "sme")
    listed = sum(1 for r in records if str(getattr(_val(r.status), "value", _val(r.status))) == "listed")
    summary_rows = [
        ("Total IPOs", total, total),
        ("Mainboard IPOs", mainboard, total),
        ("SME IPOs", sme, total),
        ("Listed IPOs", listed, total),
        ("Listing Open Price", sum(1 for r in records if _val(r.listing_price) is not None), total),
        ("Listing Day Close", sum(1 for r in records if _val(r.listing_day_close) is not None), total),
        ("ISIN", sum(1 for r in records if r.isin), total),
        ("Issue Size (Cr)", sum(1 for r in records if _val(r.issue_size_total) is not None), total),
        ("Sale Type (Fresh/OFS)", sum(1 for r in records if (r.extras or {}).get("sale_type")), total),
        ("Financials (Multi-Year)", sum(1 for r in records if _val(r.financials)), total),
        ("Revenue (Cr)", sum(1 for r in records if (r.extras or {}).get("revenue_in_cr") is not None), total),
        ("PAT (Cr)", sum(1 for r in records if (r.extras or {}).get("pat_in_cr") is not None), total),
        ("ROE (%)", sum(1 for r in records if (r.extras or {}).get("roe") is not None), total),
        ("ROCE (%)", sum(1 for r in records if (r.extras or {}).get("roce") is not None), total),
        ("P/E Ratio", sum(1 for r in records if (r.extras or {}).get("pe_ratio") is not None), total),
        ("Industry", sum(1 for r in records if _val(r.industry)), total),
        ("Company About", sum(1 for r in records if _val(r.company_about)), total),
        ("Lot Size", sum(1 for r in records if _val(r.lot_size) is not None), total),
        ("Documents (RHP/PDF)", sum(1 for r in records if _val(r.documents)), total),
    ]
    for label, cnt, tot in summary_rows:
        pct = round((cnt * 100.0) / tot, 1) if tot else 0.0
        ws_sum.append([label, cnt, tot, pct])
    _auto_width(ws_sum)

    wb.save(out_path)
    print(f"Exported {total} IPOs + {fin_rows_count} financial rows -> {out_path}")
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Export year IPO records to Excel.")
    parser.add_argument("--year", type=int, default=2025)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    export_year_excel(args.year, args.out)


if __name__ == "__main__":
    main()
