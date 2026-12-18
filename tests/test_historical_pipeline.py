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
        assert (tmp_path / "json" / "2005" / f"{r1.ipo_id}.json").exists()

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


def test_collect_year_deduplicates_sebi_and_bse_without_isin(tmp_path: Path, monkeypatch):
    from preqt_historical.sources import registry

    sebi_cand = HistoricalIssueCandidate(
        company_name="Vikran Engineering Limited",
        year=2025,
        source="sebi",
        source_identifier="sebi-vikran",
        source_url="https://sebi.gov.in/vikran.html",
        board_type=BoardType.MAINBOARD,
        documents=[("RHP", "https://sebi.gov.in/vikran-rhp.pdf")],
        lead_managers=["Pantomath Capital Advisors Private Limited"],
    )
    bse_cand = HistoricalIssueCandidate(
        company_name="Vikran Engineering Ltd",
        year=2025,
        source="bse",
        source_identifier="544496",
        source_url="https://bseindia.com/vikran",
        board_type=BoardType.MAINBOARD,
        issue_price_final=97.0,
        listing_date="2025-09-03",
        isin="INE000000001",
    )

    class FakeCollector:
        def __init__(self, name, items):
            self.name = name
            self._items = items

        def discover_year(self, http, year):
            return self._items

    monkeypatch.setattr(
        registry,
        "DEFAULT_COLLECTORS",
        (FakeCollector("sebi", [sebi_cand]), FakeCollector("bse", [bse_cand])),
    )

    records, raw_count = registry.collect_year(
        http=None,  # type: ignore[arg-type]
        year=2025,
        raw_dir=tmp_path / "raw",
        now_iso="2026-12-14T12:00:00+00:00",
    )
    assert raw_count == 2
    assert len(records) == 1
    assert records[0].issue_price_final.value == 97.0
    assert records[0].lead_managers.value == ["Pantomath Capital Advisors Private Limited"]


def test_process_year_skips_records_without_merchant_banker(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from preqt_historical import run as run_mod

    with_brlm = candidate_to_record(
        HistoricalIssueCandidate(
            company_name="With Banker Ltd",
            year=2025,
            source="sebi",
            source_identifier="with-brlm",
            source_url="https://sebi.gov.in/with",
            documents=[("RHP", "https://sebi.gov.in/with.pdf")],
            lead_managers=["JM Financial Limited"],
        ),
        now_iso="2026-12-14T12:00:00+00:00",
    )
    without_brlm = candidate_to_record(
        HistoricalIssueCandidate(
            company_name="Without Banker Ltd",
            year=2025,
            source="bse",
            source_identifier="no-brlm",
            source_url="https://bseindia.com/no",
            documents=[("RHP", "https://bseindia.com/no.pdf")],
        ),
        now_iso="2026-12-14T12:00:00+00:00",
    )

    monkeypatch.setattr(
        run_mod,
        "collect_year",
        lambda *args, **kwargs: ([with_brlm, without_brlm], 2),
    )

    store = RecordStore(tmp_path / "test.sqlite")
    settings = SimpleNamespace(
        raw_data_dir=tmp_path / "raw",
        json_out_dir=tmp_path / "json",
        cache_dir=tmp_path / "cache",
    )
    try:
        status = run_mod.process_year(store, None, settings, 2025)  # type: ignore[arg-type]
        assert status == "COMPLETE"
        saved = store.get_records_by_year(2025)
        assert [r.company_name for r in saved] == ["With Banker Ltd"]
    finally:
        store.close()


def test_cross_year_drhp_to_rhp_merge(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from preqt_historical import run as run_mod

    drhp_2006 = candidate_to_record(
        HistoricalIssueCandidate(
            company_name="Future Retail India Limited",
            year=2006,
            source="sebi",
            source_identifier="sebi-2006-future",
            source_url="https://sebi.gov.in/2006/future.html",
            documents=[("DRHP", "https://sebi.gov.in/2006/future-drhp.pdf")],
            lead_managers=["JM Financial Limited"],
            company_about="Retail chain across India.",
        ),
        now_iso="2026-12-14T12:00:00+00:00",
    )
    rhp_2007 = candidate_to_record(
        HistoricalIssueCandidate(
            company_name="Future Retail India Ltd",
            year=2007,
            source="sebi",
            source_identifier="sebi-2007-future",
            source_url="https://sebi.gov.in/2007/future.html",
            documents=[("RHP", "https://sebi.gov.in/2007/future-rhp.pdf")],
            open_date="2007-02-10",
            close_date="2007-02-14",
            issue_price_final=180.0,
            lead_managers=["JM Financial Limited"],
        ),
        now_iso="2026-12-14T13:00:00+00:00",
    )

    store = RecordStore(tmp_path / "test.sqlite")
    settings = SimpleNamespace(
        raw_data_dir=tmp_path / "raw",
        json_out_dir=tmp_path / "json",
    )
    try:
        store.upsert(drhp_2006, now_iso="2026-12-14T12:00:00+00:00")
        dump_json(drhp_2006, settings.json_out_dir)
        assert (settings.json_out_dir / "2006" / f"{drhp_2006.ipo_id}.json").exists()

        monkeypatch.setattr(run_mod, "collect_year", lambda *a, **kw: ([rhp_2007], 1))
        status = run_mod.process_year(store, None, settings, 2007)  # type: ignore[arg-type]
        assert status == "COMPLETE"
        assert store.get_records_by_year(2006) == []
        assert not (settings.json_out_dir / "2006" / f"{drhp_2006.ipo_id}.json").exists()
        saved_2007 = store.get_records_by_year(2007)
        assert len(saved_2007) == 1
        assert saved_2007[0].open_date.value == "2007-02-10"
        assert saved_2007[0].company_about.value == "Retail chain across India."
    finally:
        store.close()


def test_parse_bse_lead_managers():
    from preqt_historical.sources.bse import _parse_bse_lead_managers

    single = (
        "Kotak Mahindra Capital Company Limited^27 BKC, 1st floor, Plot No. C- 27, "
        "Mumbai, Maharashtra, 400 051, 91224336000"
    )
    assert _parse_bse_lead_managers(single) == ["Kotak Mahindra Capital Company Limited"]

    multi = (
        "Axis Capital Limited^1st Floor, Mumbai, Simran Gadh"
        "#IIFL Capital Services Limited^24th Floor, Mumbai, Dhruv Bhavsar"
        "#Nomura Financial Advisory and Securities (India) Private Limited^Ceejay House, Mumbai"
    )
    assert _parse_bse_lead_managers(multi) == [
        "Axis Capital Limited",
        "IIFL Capital Services Limited",
        "Nomura Financial Advisory and Securities (India) Private Limited",
    ]

    plain = "JM Financial Limited, ICICI Securities Limited"
    assert _parse_bse_lead_managers(plain) == ["JM Financial Limited", "ICICI Securities Limited"]


def test_parse_bse_item_filters_non_ipo_ir_flags():
    from preqt_historical.sources.bse import _parse_bse_item

    base = {"Scrip_Name": "Test Co Ltd", "Start_Dt": "2025-05-10T00:00:00", "Scrip_cd": "1234"}
    assert _parse_bse_item({**base, "IR_flag": "IPO"}, 2025) is not None
    assert _parse_bse_item({**base, "IR_flag": "FPO"}, 2025) is not None
    assert _parse_bse_item({**base, "IR_flag": "RI"}, 2025) is None
    assert _parse_bse_item({**base, "IR_flag": "OTB"}, 2025) is None
    assert _parse_bse_item({**base, "IR_flag": "DPI"}, 2025) is None
    assert _parse_bse_item({**base, "IR_flag": "OFS"}, 2025) is None
