"""End-to-end tests for Preqt historical IPO collection pipeline."""
from __future__ import annotations

from pathlib import Path

from preqt_historical.dedup import compare_records, find_duplicates
from preqt_historical.merchant_banker import (
    normalize_merchant_banker_name,
    split_merchant_bankers,
)
from preqt_historical.models import BoardType
from preqt_historical.sources.base import (
    HistoricalIssueCandidate,
    candidate_to_record,
    merge_candidate_into_record,
)
from preqt_historical.storage import RecordStore, dump_json, save_raw_payload
from preqt_historical.validator import validate_record


def test_merchant_banker_normalization_conservative():
    norm, status, _ = normalize_merchant_banker_name("JM Financial Consultants Pvt. Ltd.")
    assert norm == "JM Financial Limited"
    assert status == "verified"

    cand, status2, _ = normalize_merchant_banker_name("ABC Capital Ltd.")
    assert cand == "ABC Capital Limited"
    assert status2 == "pending_review"

    split = split_merchant_bankers("JM Financial Limited, ICICI Securities Limited; Axis Capital")
    assert split == ["JM Financial Limited", "ICICI Securities Limited", "Axis Capital"]


def test_multi_source_merge_and_validation(tmp_path: Path):
    now = "2026-12-11T12:00:00+00:00"
    nse_cand = HistoricalIssueCandidate(
        company_name="Tata Consultancy Services Limited",
        year=2004,
        source="nse",
        source_identifier="TCS",
        source_url="https://www.nseindia.com/market-data/issue-information?symbol=TCS",
        board_type=BoardType.MAINBOARD,
        open_date="2004-07-29",
        close_date="2004-08-05",
        listing_date="2004-08-25",
        issue_size_cr=4713.47,
        price_band_low=775.0,
        price_band_high=850.0,
        isin="INE467B01029",
        exchange_symbol="TCS",
        listed_at=["NSE"],
        lead_managers=["JM Financial Consultants Pvt. Ltd.", "DSP Merrill Lynch Limited"],
        raw_payload='{"symbol":"TCS"}',
    )
    sebi_cand = HistoricalIssueCandidate(
        company_name="Tata Consultancy Services Ltd",
        year=2004,
        source="sebi",
        source_identifier="sebi-tcs-2004",
        source_url="https://www.sebi.gov.in/filings/tcs-2004",
        board_type=BoardType.MAINBOARD,
        open_date="2004-07-29",
        lead_managers=["JM Financial Limited", "Citigroup Global Markets India Pvt Ltd"],
        documents=[("RHP", "https://www.sebi.gov.in/tcs-rhp.pdf")],
        raw_payload="<html>TCS</html>",
        raw_ext="html",
    )

    raw_nse = save_raw_payload(tmp_path / "raw", "nse", 2004, "TCS", nse_cand.raw_payload or "")
    rec = candidate_to_record(nse_cand, now_iso=now, raw_payload_path=str(raw_nse))
    merge_candidate_into_record(rec, sebi_cand, now_iso=now)
    v_status = validate_record(rec)

    assert v_status == "verified"
    assert len(rec.source_references) == 2
    assert len(rec.merchant_banker_assignments) >= 3


def test_store_banker_query_and_dedup(tmp_path: Path):
    now = "2026-12-11T12:00:00+00:00"
    store = RecordStore(tmp_path / "test.sqlite")
    try:
        c2005 = HistoricalIssueCandidate(
            company_name="Alpha Corp Ltd",
            year=2005,
            source="nse",
            source_identifier="ALPHA",
            source_url="https://nse.example/alpha",
            board_type=BoardType.MAINBOARD,
            open_date="2005-05-10",
            issue_size_cr=120.0,
            lead_managers=["JM Financial Limited"],
        )
        c2006 = HistoricalIssueCandidate(
            company_name="Beta Infra Ltd",
            year=2006,
            source="bse",
            source_identifier="532000",
            source_url="https://bse.example/beta",
            board_type=BoardType.MAINBOARD,
            open_date="2006-03-15",
            issue_size_cr=250.0,
            lead_managers=["JM Financial Consultants Pvt. Ltd."],
        )
        r1 = candidate_to_record(c2005, now_iso=now)
        r2 = candidate_to_record(c2006, now_iso=now)

        assert store.upsert(r1, now_iso=now) == "created"
        assert store.upsert(r1, now_iso=now) == "unchanged"
        assert store.upsert(r2, now_iso=now) == "created"

        dump_json(r1, tmp_path / "json")
        assert (tmp_path / "json" / f"{r1.ipo_id}.json").exists()

        jm_history = store.query_by_merchant_banker("JM Financial")
        assert [row["issue_year"] for row in jm_history] == [2005, 2006]

        assert compare_records(r1, r2) is None

        r1_dup = candidate_to_record(
            HistoricalIssueCandidate(
                company_name="Alpha Corp Limited",
                year=2005,
                source="sebi",
                source_identifier="sebi-alpha",
                source_url="https://sebi.example/alpha",
                open_date="2005-05-10",
                isin="INE999A01010",
            ),
            now_iso=now,
        )
        dups = find_duplicates([r1, r1_dup])
        assert len(dups) == 1
        assert store.record_duplicate_candidate(dups[0].ipo_id_a, dups[0].ipo_id_b, dups[0].score, dups[0].reasons, now)
    finally:
        store.close()
