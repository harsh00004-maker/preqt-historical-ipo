"""Tests for any-PDF enrichment, StateStore, and Steps 1-5 staging normalizers."""
from __future__ import annotations

import json
from pathlib import Path

from preqt_historical.models import BoardType, Document, FinancialRow, IpoRecord, IssueType, Money, ObjectOfIssue, Provenanced
from preqt_historical.normalize import (
    build_step1_payload_from_record,
    build_step2_payload_from_record,
    build_step3_payload_from_record,
    build_step4_payload_from_record,
    build_step5_payload_from_record,
)
from preqt_historical.pdf_enrich.extract import extract_extras, extract_fields
from preqt_historical.pdf_enrich.locate import locate_pdf_urls
from preqt_historical.pdf_enrich.merge import merge_into_record
from preqt_historical.pdf_enrich.parse import ParsedProspectus
from preqt_historical.preqt_client import extract_deal_id
from preqt_historical.state import StateStore


def _make_record(**kwargs) -> IpoRecord:
    defaults = {
        "ipo_id": "hist-2006-test01",
        "company_name": "Acme Test Limited",
        "slug": "acme-test-limited",
        "detail_url": "https://www.sebi.gov.in/test.pdf",
        "board_type": BoardType.MAINBOARD,
        "issue_year": 2006,
        "scraped_at": "2026-12-15T00:00:00+00:00",
    }
    defaults.update(kwargs)
    return IpoRecord.build(**defaults)


def test_locate_pdf_urls_accepts_any_pdf_prioritized() -> None:
    rec = _make_record(
        documents=Provenanced.from_detail(
            [
                Document(doc_type="ADDENDUM", url="https://example.com/addendum.pdf"),
                Document(doc_type="DRHP", url="https://example.com/drhp.pdf"),
                Document(doc_type="RHP", url="https://example.com/rhp.pdf"),
            ]
        )
    )
    urls = locate_pdf_urls(rec)
    assert [u[0] for u in urls] == ["RHP", "DRHP", "ADDENDUM"]


def test_extract_and_merge_non_destructive() -> None:
    pages = [
        "ACME TEST LIMITED\n100% BOOK BUILT ISSUE\nFace Value of Rs. 10 each\n",
        "GENERAL INFORMATION\nRegistered Office: 123 MG Road, Mumbai 400001\nWebsite: www.acmetest.com\n"
        "Registrar to the Issue: Link Intime India Private Limited\nSEBI Regn No: INM000010927\n",
        "THE OFFER\nBid/Issue Opens On: February 02, 2006\nBid/Issue Closes On: February 07, 2006\n"
        "Finalisation of Basis of Allotment: February 15, 2006\nInitiation of Refunds: February 16, 2006\n"
        "Credit of Equity Shares to Demat Accounts: February 17, 2006\nCommencement of Trading: February 20, 2006\n"
        "Price Band: Rs. 100 to Rs. 120\nMinimum Bid Lot: 50 Equity Shares\n",
        "CAPITAL STRUCTURE\nPre-Issue Promoter Shareholding: 74.5%\nPost-Issue Promoter Shareholding: 55.2%\n"
        "Pre-Issue Equity Shares: 10,000,000\nPost-Issue Equity Shares: 13,500,000\n",
    ]
    pp = ParsedProspectus(
        pages=pages,
        sections={"general_information": (1, 2), "the_offer": (2, 3), "capital_structure": (3, 4)},
        doc_type="PDF",
    )
    extracted = extract_fields(pp)
    extras = extract_extras(pp)

    rec = _make_record(open_date=Provenanced.from_detail("2006-02-01"))
    filled, conflicts = merge_into_record(rec, extracted, "PDF", extras=extras)

    assert filled >= 8
    assert conflicts == 1  # open_date kept as 2006-02-01, conflict logged
    assert rec.open_date.value == "2006-02-01"
    assert rec.allotment_date.value == "2006-02-15"
    assert rec.refund_date.value == "2006-02-16"
    assert rec.credit_date.value == "2006-02-17"
    assert rec.listing_date.value == "2006-02-20"
    assert rec.lot_size.value == 50
    assert rec.pre_issue_promoter_holding.value == 74.5
    assert rec.extras["merchant_banker_sebi_reg"] == "INM000010927"
    assert rec.extras["share_holding_post_issue"] == "13500000"


def test_state_store_idempotency(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite"
    store = StateStore(db)
    assert store.get_deal("acme-test") is None
    store.upsert("acme-test", "deal-123", 1)
    assert store.get_deal("acme-test") == ("deal-123", 1)
    store.upsert("acme-test", "deal-123", 5)
    assert store.get_deal("acme-test") == ("deal-123", 5)
    assert store.count() == 1
    store.close()


def test_normalize_steps_1_to_5() -> None:
    rec = _make_record(
        open_date=Provenanced.from_detail("2006-02-02"),
        close_date=Provenanced.from_detail("2006-02-07"),
        price_band_low=Provenanced.from_detail(260.0),
        price_band_high=Provenanced.from_detail(310.0),
        face_value=Provenanced.from_detail(10.0),
        lot_size=Provenanced.from_detail(20),
        issue_size_total=Provenanced.from_detail(Money(amount=2565000000.0, raw="₹256.5 Cr")),
        lead_managers=Provenanced.from_detail(["JM Morgan Stanley Private Limited"]),
        company_about=Provenanced.from_detail("Infrastructure developer."),
        objects_of_issue=Provenanced.from_detail([ObjectOfIssue(purpose="Power projects", amount=2000000000.0)]),
        financials=Provenanced.from_detail(
            [
                FinancialRow(period="FY2005", metric="Total Income", value=120.0),
                FinancialRow(period="FY2005", metric="PAT", value=18.0),
            ]
        ),
        extras={"revenue_in_cr": "120.0", "pat_in_cr": "18.0", "share_holding_post_issue": "50000000"},
    )
    p1 = build_step1_payload_from_record(rec)
    assert p1["slug"] == "acme-test-limited"
    assert p1["issue_size"]["data"]["overall"] == 256.5
    assert p1["min_investment"]["data"]["amount_in_inr"] == 6200.0

    p2 = build_step2_payload_from_record(rec, "deal-1")
    assert p2["overview"]["ipo_timeline"]["status"] is True
    assert p2["overview"]["utilisation_of_funds"]["status"] is True

    p3 = build_step3_payload_from_record(rec, "deal-1")
    assert p3["business"]["business_model"]["status"] is True

    p4 = build_step4_payload_from_record(rec, "deal-1")
    assert p4["financial_highlights"]["financial_trends"]["status"] is True

    p5 = build_step5_payload_from_record(rec, "deal-1")
    assert p5["industry_overview"]["status"] is True

    assert extract_deal_id({"data": {"data": {"id": "deal-1"}}}) == "deal-1"


def test_merge_syncs_merchant_banker_extras_for_single_banker(record_factory):
    from preqt_historical.models import MerchantBankerAssignment

    rec = record_factory(
        ipo_id="ipo-mb-1",
        slug="mb-sync-test",
        company_name="MB Sync Test Ltd",
    )
    rec.merchant_banker_assignments = [
        MerchantBankerAssignment(
            raw_name="Expert Global Consultants Private Limited",
            normalized_name="Expert Global Consultants Private Limited",
            role="BRLM",
            source="bse",
        )
    ]
    merge_into_record(
        rec,
        {},
        doc_type="RHP",
        extras={
            "merchant_banker_sebi_reg": "INM000012874",
            "merchant_banker_website": "https://www.expertglobal.in",
        },
    )
    assert rec.merchant_banker_assignments[0].sebi_registration_no == "INM000012874"
    assert rec.merchant_banker_assignments[0].website == "https://www.expertglobal.in"


def test_extract_financials_wrapped_rhp_table():
    from preqt_historical.pdf_enrich.extract import extract_financials
    from preqt_historical.pdf_enrich.parse import ParsedProspectus

    page = "\n".join([
        "Summary of Restated Consolidated Financial Information",
        "(₹ in million, except per share data or expressed in %)",
        "Particulars",
        "As at and for the Financial Year ended",
        "March 31, 2025",
        "March 31, 2024",
        "March 31, 2023",
        "Net Worth(5)",
        "4,147.92",
        "3,226.05",
        "2,516.09",
        "Revenue from operations",
        "9,226.80",
        "7,802.30",
        "7,968.25",
        "Restated profit after tax for the year",
        "853.00",
        "(120.50)",
        "599.17",
    ])
    pp = ParsedProspectus(pages=[page], sections={"summary_of_offer": (0, 0)})
    ex = extract_financials(pp)
    assert ex is not None
    rows = {(r.period, r.metric): r.value for r in ex.value}
    assert rows[("March 31, 2025", "Revenue")] == 9_226_800_000.0
    assert rows[("March 31, 2024", "PAT")] == -120_500_000.0
    assert rows[("March 31, 2023", "Net Worth")] == 2_516_090_000.0
