"""Unit tests for the Anchor Investor Scraper module."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from anchor_scraper.detector import AnchorDocumentAnalysis
from anchor_scraper.extractor import TableExtractionResult
from anchor_scraper.models import (
    AnchorExtractionRecord,
    AnchorInvestorEntry,
    AnchorIpoSummary,
)
from anchor_scraper.normalizer import normalize_investor_name
from anchor_scraper.orm import IpoAnchorInvestorRow, IpoAnchorSummaryRow
from anchor_scraper.storage import AnchorStore, dump_anchor_json
from anchor_scraper.validator import validate_anchor_extraction


def _sample_summary(total_shares: float = 300.0, count: int | None = 2) -> AnchorIpoSummary:
    return AnchorIpoSummary(
        ipo_id="hist-2024-test-1",
        company_name="Test Anchor Co Limited",
        issue_year=2024,
        total_anchor_shares=total_shares,
        total_anchor_amount=total_shares * 100.0,
        anchor_allocation_price=100.0,
        reported_investor_count=count,
        extracted_investor_count=2,
        source="bse_notice",
        source_url="https://www.bseindia.com/example.pdf",
    )


def _sample_analysis() -> AnchorDocumentAnalysis:
    return AnchorDocumentAnalysis(
        is_final_allocation_doc=True,
        doc_kind="final_allocation",
        pages_text=["Anchor Investor Allocation"],
        is_scanned=False,
        anchor_allocation_price=100.0,
        total_anchor_shares=300.0,
        reported_investor_count=2,
    )


def test_normalizer_preserves_distinct_entities():
    a = normalize_investor_name("AXIS MUTUAL FUND\nTRUSTEE LTD A / C\nAXIS INDIA FUND")
    b = normalize_investor_name("AXIS MUTUAL FUND\nTRUSTEE LTD A / C\nAXIS EQUITY SAVINGS FUND")
    assert a == "AXIS MUTUAL FUND TRUSTEE LTD A/C AXIS INDIA FUND"
    assert b == "AXIS MUTUAL FUND TRUSTEE LTD A/C AXIS EQUITY SAVINGS FUND"
    assert a != b


def test_validator_passes_consistent_extraction():
    summary = _sample_summary()
    analysis = _sample_analysis()
    ext = TableExtractionResult(
        table_found=True,
        found_total_row=True,
        table_total_shares=300.0,
        table_total_amount=30000.0,
        investors=[
            AnchorInvestorEntry(
                ipo_id="hist-2024-test-1",
                sr_no=1,
                investor_name="FUND A",
                normalized_investor_name="FUND A",
                shares_allocated=100.0,
                allocation_price=100.0,
                allocation_amount=10000.0,
                source_url="https://www.bseindia.com/example.pdf",
                document_date="2024-12-20",
            ),
            AnchorInvestorEntry(
                ipo_id="hist-2024-test-1",
                sr_no=2,
                investor_name="FUND B",
                normalized_investor_name="FUND B",
                shares_allocated=200.0,
                allocation_price=100.0,
                allocation_amount=20000.0,
                source_url="https://www.bseindia.com/example.pdf",
                document_date="2024-12-20",
            ),
        ],
    )
    res = validate_anchor_extraction(summary, analysis, ext)
    assert res.status == "pass"
    assert res.reasons == []


def test_validator_flags_arithmetic_and_sequence_errors():
    summary = _sample_summary(total_shares=300.0, count=2)
    analysis = _sample_analysis()
    ext = TableExtractionResult(
        table_found=True,
        found_total_row=True,
        investors=[
            AnchorInvestorEntry(
                ipo_id="hist-2024-test-1",
                sr_no=1,
                investor_name="FUND A",
                normalized_investor_name="FUND A",
                shares_allocated=100.0,
                allocation_price=100.0,
                allocation_amount=99999.0,  # mismatch
                source_url="https://www.bseindia.com/example.pdf",
                document_date="2024-12-20",
            ),
            AnchorInvestorEntry(
                ipo_id="hist-2024-test-1",
                sr_no=3,  # skipped 2
                investor_name="FUND B",
                normalized_investor_name="FUND B",
                shares_allocated=150.0,  # sum=250 != 300
                allocation_price=100.0,
                allocation_amount=15000.0,
                source_url="https://www.bseindia.com/example.pdf",
                document_date="2024-12-20",
            ),
        ],
    )
    res = validate_anchor_extraction(summary, analysis, ext)
    assert res.status == "review_required"
    assert any("shares*price != amount" in r for r in res.reasons)
    assert any("Sum of shares" in r for r in res.reasons)
    assert any("Missing Sr. No." in r for r in res.reasons)


def test_anchor_store_and_json(tmp_path):
    db_path = tmp_path / "test.sqlite"
    astore = AnchorStore(db_path)
    inv = AnchorInvestorEntry(
        sr_no=1,
        investor_name="FUND A",
        normalized_investor_name="FUND A",
        shares_allocated=300.0,
        allocation_price=100.0,
        allocation_amount=30000.0,
    )
    out = AnchorExtractionRecord(
        summary=_sample_summary(count=1),
        investors=[inv],
        validation_status="pass",
        validation_reasons=[],
        updated_at="2024-12-20T00:00:00Z",
    )
    json_path = dump_anchor_json(out, tmp_path / "anchor_json")
    assert json_path.exists()

    astore.save(out)
    with Session(astore.engine) as s:
        assert s.get(IpoAnchorSummaryRow, "hist-2024-test-1").validation_status == "pass"
        rows = list(s.scalars(select(IpoAnchorInvestorRow)))
        assert len(rows) == 1

    # Now save as review_required -> investor DB rows must be cleared
    out.validation_status = "review_required"
    out.validation_reasons = ["test review"]
    astore.save(out)
    with Session(astore.engine) as s:
        assert s.get(IpoAnchorSummaryRow, "hist-2024-test-1").validation_status == "review_required"
        rows = list(s.scalars(select(IpoAnchorInvestorRow)))
        assert len(rows) == 0
    astore.close()
