"""Unit tests for SEBI PDF cover-page metadata extraction."""
from __future__ import annotations

from preqt_historical.models import IssueType
from preqt_historical.sources.base import (
    HistoricalIssueCandidate,
    candidate_to_record,
    merge_candidate_into_record,
)
from preqt_historical.sources.sebi_pdf import (
    _discover_toc_target_pages,
    _is_unreadable_text,
    extract_cover_metadata_from_text,
    extract_sections_metadata_from_text,
)


def test_extract_cover_metadata_side_by_side_layout():
    sample = """
    LISTING
    The Equity Shares are proposed to be listed on the National Stock Exchange of India Limited
    and the Bombay Stock Exchange Limited.

    BOOK RUNNING LEAD MANAGERS REGISTRAR TO THE ISSUE
    SBI CAPITAL MARKETS
    LIMITED
    202, Maker Tower - E
    Cuffe Parade
    Mumbai 400 005, India
    Tel: (91 22) 2218 9166
    Ph: 91-33-2282 9330
    Email: ubi_fpo@sbicaps.com

    CITIGROUP GLOBAL MARKETS
    INDIA PRIVATE LIMITED
    Bakhtawar, 4th Floor
    Nariman Point, Mumbai - 400 021
    Website: www.citibank.co.in

    MCS Limited
    Sri Venkatesh Bhavan
    Plot No. 27, Road No. 11
    MIDC Area, Andheri East
    Mumbai - 400 093, India
    Email: ubifpo@mcsind.com

    ISSUE PROGRAMME
    BID / ISSUE OPENS ON [.]
    """
    meta = extract_cover_metadata_from_text(sample)
    assert meta.listed_at == ["NSE", "BSE"]
    assert meta.lead_managers == [
        "SBI CAPITAL MARKETS LIMITED",
        "CITIGROUP GLOBAL MARKETS INDIA PRIVATE LIMITED",
    ]
    assert meta.registrar == "MCS Limited"


def test_extract_cover_metadata_stacked_registrar_layout():
    sample = """
    LISTING
    Proposed to be listed on BSE.

    BOOK RUNNING LEAD MANAGERS
    JM FINANCIAL CONSULTANTS
    PRIVATE LIMITED
    Mumbai 400 021

    REGISTRAR TO THE ISSUE
    Link Intime India Private Limited
    C-101, 247 Park, Mumbai 400 083

    ISSUE PROGRAMME
    """
    meta = extract_cover_metadata_from_text(sample)
    assert meta.listed_at == ["BSE"]
    assert meta.lead_managers == ["JM FINANCIAL CONSULTANTS PRIVATE LIMITED"]
    assert meta.registrar == "Link Intime India Private Limited"


def test_extract_cover_metadata_rich_issuer_fields_and_reservations():
    sample = """
    Red Herring Prospectus
    100% Book Building Issue
    Tanla Solutions Limited was originally incorporated on July 28, 1995 as Tanla Solutions Pvt Ltd.
    Registered Office: Tanla Technology Centre, Hi-Tec City, Hyderabad 500 081
    Website: www.tanlasolutions.com
    Public Issue of Equity Shares of face value of Rs. 2 each.
    Not more than 50% of the Net Issue shall be allocated to Qualified Institutional Buyers,
    not less than 15% of the Net Issue to Non-Institutional Bidders and
    not less than 35% of the Net Issue to Retail Individual Bidders.

    LISTING
    National Stock Exchange of India Limited and Bombay Stock Exchange Limited.
    """
    meta = extract_cover_metadata_from_text(sample)
    assert meta.doc_type == "RHP"
    assert meta.issue_type == IssueType.BOOK_BUILT
    assert meta.incorporation_year == 1995
    assert meta.registered_office == "Tanla Technology Centre, Hi-Tec City, Hyderabad 500 081"
    assert meta.company_website == "www.tanlasolutions.com"
    assert meta.face_value == 2.0
    assert meta.qib_reservation == 50.0
    assert meta.nii_reservation == 15.0
    assert meta.retail_reservation == 35.0


def test_rhp_overrides_drhp_in_merge():
    now = "2026-12-14T12:00:00+00:00"
    drhp = HistoricalIssueCandidate(
        company_name="Tanla Solutions Ltd",
        year=2005,
        source="sebi",
        source_identifier="tanla-drhp",
        source_url="https://sebi.gov.in/drhp.html",
        face_value=10.0,
        documents=[("DRHP", "https://sebi.gov.in/drhp.pdf")],
    )
    rhp = HistoricalIssueCandidate(
        company_name="Tanla Solutions Ltd",
        year=2005,
        source="sebi",
        source_identifier="tanla-rhp",
        source_url="https://sebi.gov.in/rhp.html",
        face_value=2.0,
        issue_size_cr=420.0,
        documents=[("RHP", "https://sebi.gov.in/rhp.pdf")],
    )
    rec = candidate_to_record(drhp, now_iso=now)
    merge_candidate_into_record(rec, rhp, now_iso=now)

    assert rec.face_value.value == 2.0
    assert rec.issue_size_total.value is not None
    assert rec.documents.value is not None
    assert [d.doc_type for d in rec.documents.value] == ["RHP", "DRHP"]


def test_extract_sections_metadata_fills_extended_fields():
    sample = """
    ISSUE PROGRAMME
    BID / ISSUE OPENS ON: September 10, 2025
    BID / ISSUE CLOSES ON: September 12, 2025
    Finalisation of Basis of Allotment: September 15, 2025
    Initiation of Refunds: September 16, 2025
    Credit of Equity Shares: September 16, 2025
    Commencement of Trading: September 17, 2025

    THE ISSUE
    Price Band: ₹ 92 to ₹ 97
    Minimum Bid Lot: 150 Equity Shares
    Total Issue Size: ₹ 772.00 Crores
    Fresh Issue aggregating up to ₹ 721.00 Crores
    Offer for Sale aggregating up to ₹ 51.00 Crores
    Market Maker: Hem Finlease Private Limited

    Our Promoters are Rakesh Markhedkar and Nakul Markhedkar.
    Pre-Issue Promoter shareholding: 73.5%
    Post-Issue Promoter shareholding: 55.2%

    OBJECTS OF THE ISSUE
    1. Funding capital expenditure requirements of ₹ 541.00 Crores
    2. General corporate purposes

    SUMMARY OF FINANCIAL INFORMATION
    FY2025 915.85 77.82 465.10
    FY2024 785.94 74.83 387.28
    """
    meta = extract_sections_metadata_from_text(sample)
    assert meta.open_date == "2025-09-10"
    assert meta.close_date == "2025-09-12"
    assert meta.allotment_date == "2025-09-15"
    assert meta.refund_date == "2025-09-16"
    assert meta.credit_date == "2025-09-16"
    assert meta.listing_date == "2025-09-17"
    assert meta.price_band_low == 92.0
    assert meta.price_band_high == 97.0
    assert meta.lot_size == 150
    assert meta.issue_size_cr == 772.0
    assert meta.fresh_issue_size_cr == 721.0
    assert meta.offer_for_sale_size_cr == 51.0
    assert meta.market_maker == "Hem Finlease Private Limited"
    assert meta.promoters == ["Rakesh Markhedkar", "Nakul Markhedkar"]
    assert meta.pre_issue_promoter_holding == 73.5
    assert meta.post_issue_promoter_holding == 55.2
    assert len(meta.objects_of_issue) == 2
    assert len(meta.financials) == 6


def test_unreadable_text_and_toc_jump():
    assert _is_unreadable_text("") is True
    assert _is_unreadable_text("(cid:12)(cid:45)(cid:99) hello world " * 3) is True
    assert _is_unreadable_text("Red Herring Prospectus of Vikran Engineering Limited") is False

    toc = [
        "OBJECTS OF THE ISSUE .................... 82\n"
        "RESTATED FINANCIAL INFORMATION .......... 145\n"
    ]
    targets = _discover_toc_target_pages(toc, total_pages=200)
    assert 81 in targets
    assert 144 in targets


def test_extract_cover_metadata_brlm_parenthetical_and_program():
    sample = """
    BOOK RUNNING LEAD MANAGERS (“BRLMs”) REGISTRAR TO THE ISSUE
    1. ICICI Securities Limited
    Mumbai 400 020, India
    2. Citigroup Global Markets India Private Limited
    Mumbai 400 021, India
    Intime Spectrum Registry Limited
    Mumbai 400 078, India
    BID/ISSUE PROGRAM
    BID/ISSUE OPENS ON: October 30, 2006 BID/ISSUE CLOSES ON: November 2, 2006
    """
    meta = extract_cover_metadata_from_text(sample)
    assert meta.lead_managers == [
        "ICICI Securities Limited",
        "Citigroup Global Markets India Private Limited",
    ]
    assert meta.registrar == "Intime Spectrum Registry Limited"


def test_extract_cover_metadata_same_line_and_wrapped_heading():
    sample1 = """
    BOOK RUNNING LEAD MANAGER TO THE ISSUE REGISTRAR TO THE ISSUE
    KEYNOTE CORPORATE SERVICES LIMITED BIGSHARE SERVICES PRIVATE LIMITED
    Mumbai - 400 021.
    ISSUE SCHEDULE
    """
    meta1 = extract_cover_metadata_from_text(sample1)
    assert meta1.lead_managers == ["KEYNOTE CORPORATE SERVICES LIMITED"]
    assert meta1.registrar == "BIGSHARE SERVICES PRIVATE LIMITED"

    sample2 = """
    BOOK RUNNING LEAD
    MANAGER
    REGISTRAR TO THE ISSUE
    Kotak Mahindra Capital Company
    Limited
    Mumbai 400 021
    Intime Spectrum Registry Limited
    Mumbai 400 078
    BID/ISSUE PROGRAMME
    """
    meta2 = extract_cover_metadata_from_text(sample2)
    assert meta2.lead_managers == ["Kotak Mahindra Capital Company Limited"]
    assert meta2.registrar == "Intime Spectrum Registry Limited"


def test_extract_sections_column_financials_and_price_band_of():
    sample = """
    Price Band of Rs. 155 to Rs. 185 per Equity Share.
    Fresh Issue of 12,000,000 Equity Shares aggregating Rs. 144 Crores
    and Offer for Sale of 4,500,000 Equity Shares aggregating Rs. 54 Crores.
    Upon completion of this Issue, our Promoter will continue to own 66% of our Equity Shares.

    SELECTED FINANCIAL DATA OF OUR COMPANY
    March 31, 2005  March 31, 2004
    Total Income 107.70 35.46
    Profit after tax 20.50 5.10
    Net worth 590.29 515.23
    """
    meta = extract_sections_metadata_from_text(sample)
    assert meta.price_band_low == 155.0
    assert meta.price_band_high == 185.0
    assert meta.fresh_issue_size_cr == 144.0
    assert meta.offer_for_sale_size_cr == 54.0
    assert meta.post_issue_promoter_holding == 66.0
    assert len(meta.financials) == 6
