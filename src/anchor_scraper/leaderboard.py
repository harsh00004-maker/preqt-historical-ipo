"""Step 3: Generate screenshot-style Anchor Investor Leaderboard from SQLite.

Joins `data/anchor_records.sqlite` (`ipo_anchor_investors` + `anchor_investors`)
with `data/records.sqlite` (`ipo_records`) on `ipo_id` to compute per-parent-group
IPO counts, SME/Mainboard split, Amount Invested (Cr.), and Listing Gain/Loss.
"""
from __future__ import annotations

import csv
import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Optional

ANCHOR_DB_PATH = Path("data/anchor_records.sqlite")
IPO_DB_PATH = Path("data/records.sqlite")
OUT_CSV_PATH = Path("data/anchor_leaderboard.csv")
OUT_JSON_PATH = Path("data/anchor_leaderboard.json")


def _unwrap_float(field) -> Optional[float]:
    """Unwrap either a raw number or a FieldValue dict {'value': ...} to float."""
    if isinstance(field, dict):
        field = field.get("value")
    if field is None:
        return None
    try:
        return float(field)
    except (TypeError, ValueError):
        return None


def _extract_listing_gain_pct(record_json: str) -> Optional[float]:
    """Extract listing_gain_pct from IpoRecord JSON, computing from prices if needed."""
    try:
        data = json.loads(record_json)
    except Exception:
        return None
    gain_pct = _unwrap_float(data.get("listing_gain_pct"))
    if gain_pct is not None:
        return gain_pct
    listing_price = _unwrap_float(data.get("listing_price"))
    issue_price = _unwrap_float(data.get("issue_price_final")) or _unwrap_float(data.get("price_band_high"))
    if listing_price is not None and issue_price:
        try:
            return ((listing_price - issue_price) / issue_price) * 100.0
        except ZeroDivisionError:
            return None
    return None


def build_leaderboard(
    anchor_db: Path = ANCHOR_DB_PATH,
    ipo_db: Path = IPO_DB_PATH,
    issue_year: Optional[int] = None,
    board_filter: Optional[str] = None,
    min_ipos: int = 1,
) -> list[dict]:
    """Compute aggregated anchor investor leaderboard rows."""
    ipo_conn = sqlite3.connect(ipo_db)
    ipo_meta: dict[str, dict] = {}
    for ipo_id, company_name, board_type, yr, data_json in ipo_conn.execute(
        "SELECT ipo_id, company_name, board_type, issue_year, data FROM ipo_records"
    ):
        ipo_meta[ipo_id] = {
            "company_name": company_name,
            "board_type": (board_type or "mainboard").lower(),
            "issue_year": yr,
            "listing_gain_pct": _extract_listing_gain_pct(data_json),
        }
    ipo_conn.close()

    anc_conn = sqlite3.connect(anchor_db)
    anc_conn.row_factory = sqlite3.Row
    rows = anc_conn.execute(
        """
        SELECT
            a.ipo_id,
            a.allocation_amount,
            s.issue_year AS summary_year,
            inv.parent_entity,
            inv.investor_type
        FROM ipo_anchor_investors a
        JOIN anchor_investors inv ON inv.id = a.anchor_investor_id
        JOIN ipo_anchor_summaries s ON s.ipo_id = a.ipo_id
        """
    ).fetchall()
    anc_conn.close()

    # Aggregate by parent_entity, deduplicating IPOs per parent for counts
    groups: dict[str, dict] = defaultdict(
        lambda: {
            "ipo_boards": {},
            "ipo_gains": {},
            "amount_inr": 0.0,
            "types": set(),
        }
    )

    for r in rows:
        ipo_id = r["ipo_id"]
        meta = ipo_meta.get(ipo_id, {})
        yr = meta.get("issue_year") or r["summary_year"]
        board = meta.get("board_type", "mainboard")

        if issue_year is not None and yr != issue_year:
            continue
        if board_filter is not None and board != board_filter.lower():
            continue

        g = groups[r["parent_entity"]]
        g["ipo_boards"][ipo_id] = board
        g["ipo_gains"][ipo_id] = meta.get("listing_gain_pct")
        g["amount_inr"] += float(r["allocation_amount"] or 0.0)
        if r["investor_type"]:
            g["types"].add(r["investor_type"])

    leaderboard: list[dict] = []
    for parent, g in groups.items():
        total_ipos = len(g["ipo_boards"])
        if total_ipos < min_ipos:
            continue
        sme_ipos = sum(1 for b in g["ipo_boards"].values() if b == "sme")
        mainboard_ipos = sum(1 for b in g["ipo_boards"].values() if b == "mainboard")

        listed_gain = sum(1 for pct in g["ipo_gains"].values() if pct is not None and pct > 0)
        listed_loss = sum(1 for pct in g["ipo_gains"].values() if pct is not None and pct <= 0)
        listed_known = listed_gain + listed_loss

        leaderboard.append(
            {
                "investor_name": parent,
                "investor_types": ", ".join(sorted(g["types"])),
                "total_ipos": total_ipos,
                "sme_ipos": sme_ipos,
                "mainboard_ipos": mainboard_ipos,
                "amount_invested_cr": round(g["amount_inr"] / 1e7, 2),
                "amount_invested_inr": round(g["amount_inr"], 2),
                "listed_in_gain": listed_gain,
                "listed_in_loss": listed_loss,
                "listed_gain_pct_share": round((listed_gain / listed_known) * 100, 1) if listed_known else None,
            }
        )

    leaderboard.sort(key=lambda x: (x["total_ipos"], x["amount_invested_cr"]), reverse=True)
    return leaderboard


def export_leaderboard(
    anchor_db: Path = ANCHOR_DB_PATH,
    ipo_db: Path = IPO_DB_PATH,
    out_csv: Path = OUT_CSV_PATH,
    out_json: Path = OUT_JSON_PATH,
    min_ipos: int = 2,
) -> list[dict]:
    """Build and write leaderboard to CSV and JSON."""
    rows = build_leaderboard(anchor_db=anchor_db, ipo_db=ipo_db, min_ipos=min_ipos)
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    if rows:
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

    out_json.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return rows


def main() -> None:
    rows = export_leaderboard()
    print(f"Generated leaderboard with {len(rows)} parent investors/groups.")
    print(f"Saved CSV : {OUT_CSV_PATH}")
    print(f"Saved JSON: {OUT_JSON_PATH}\n")
    print(f"{'Investor / Group':<30} {'Total':>5} {'SME':>4} {'Main':>5} {'Invested(Cr)':>13} {'Gain / Loss':>13}")
    print("-" * 76)
    for r in rows[:15]:
        gl = f"{r['listed_in_gain']}G / {r['listed_in_loss']}L"
        print(
            f"{r['investor_name'][:29]:<30} "
            f"{r['total_ipos']:>5} "
            f"{r['sme_ipos']:>4} "
            f"{r['mainboard_ipos']:>5} "
            f"{r['amount_invested_cr']:>13.2f} "
            f"{gl:>13}"
        )


if __name__ == "__main__":
    main()
