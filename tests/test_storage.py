"""Unit tests for RecordStore persistence and file output helpers."""
from __future__ import annotations

from pathlib import Path

from preqt_historical.merchant_banker import build_assignment
from preqt_historical.storage import RecordStore, dump_json, save_raw_payload


def test_upsert_created_unchanged_updated(store: RecordStore, record_factory):
    now = "2026-12-11T12:00:00+00:00"
    rec = record_factory(
        ipo_id="ipo-alpha-2005",
        slug="alpha-2005",
        company_name="Alpha Corp Ltd",
        open_date="2005-05-10",
        issue_size_cr=120.0,
        bankers=[build_assignment("JM Financial Limited", source="nse")],
    )

    assert store.upsert(rec, now_iso=now) == "created"
    assert store.upsert(rec, now_iso=now) == "unchanged"

    # Non-destructive gap-fill: existing issue_size_total & open_date stay intact,
    # while missing price_band_high and new source/banker are added.
    incoming = record_factory(
        ipo_id="ipo-alpha-2005",
        slug="alpha-2005",
        company_name="Alpha Corp Ltd",
        price_high=250.0,
        sources=["sebi"],
        bankers=[build_assignment("ICICI Securities Limited", source="sebi")],
    )
    assert store.upsert(incoming, now_iso=now) == "updated"

    fetched = store.get_record("ipo-alpha-2005")
    assert fetched is not None
    assert fetched.open_date.value == "2005-05-10"
    assert fetched.issue_size_total.value is not None
    assert fetched.price_band_high.value == 250.0
    assert len(fetched.source_references) == 2
    assert len(fetched.merchant_banker_assignments) == 2

    # Explicit overwrite=True replaces existing fields
    rec.company_name = "Alpha Corp Limited"
    assert store.upsert(rec, now_iso=now, overwrite=True) == "updated"
    fetched2 = store.get_record("ipo-alpha-2005")
    assert fetched2 is not None
    assert fetched2.company_name == "Alpha Corp Limited"


def test_query_by_merchant_banker_and_year_runs(store: RecordStore, record_factory):
    now = "2026-12-11T12:00:00+00:00"
    r1 = record_factory(
        ipo_id="ipo-alpha-2005",
        slug="alpha-2005",
        company_name="Alpha Corp Ltd",
        open_date="2005-05-10",
        bankers=[build_assignment("JM Financial Limited", source="nse")],
    )
    r2 = record_factory(
        ipo_id="ipo-beta-2006",
        slug="beta-2006",
        company_name="Beta Infra Ltd",
        open_date="2006-03-15",
        bankers=[build_assignment("JM Financial Consultants Pvt. Ltd.", source="bse")],
    )
    store.upsert(r1, now_iso=now)
    store.upsert(r2, now_iso=now)

    history = store.query_by_merchant_banker("JM Financial")
    assert [row["issue_year"] for row in history] == [2005, 2006]

    store.upsert_year_run(
        2005,
        discovered_count=10,
        processed_count=10,
        success_count=9,
        failed_count=1,
        duplicate_count=0,
        missing_count=0,
        validation_status="PARTIAL",
        status="COMPLETE",
        last_run=now,
    )
    yr = store.get_year_run(2005)
    assert yr is not None
    assert yr.status == "COMPLETE"
    assert yr.success_count == 9


def test_dump_json_and_save_raw_payload(tmp_path: Path, record_factory):
    rec = record_factory(ipo_id="ipo-alpha-2005", slug="alpha-2005", open_date="2005-05-10")
    json_path = dump_json(rec, tmp_path / "json")
    assert json_path == tmp_path / "json" / "2005" / "ipo-alpha-2005.json"
    assert json_path.exists()

    raw_path = save_raw_payload(tmp_path / "raw", "nse", 2005, "ALPHA", '{"ok": true}')
    assert raw_path.exists()
    assert raw_path.read_text(encoding="utf-8") == '{"ok": true}'
