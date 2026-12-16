"""Unit tests for multi-attribute IPO record deduplication."""
from __future__ import annotations

from preqt_historical.dedup import compare_records, find_duplicates, normalize_company_key


def test_compare_records_same_ipo_id_returns_none(record_factory):
    r1 = record_factory(ipo_id="ipo-1", isin="INE001A01010")
    assert compare_records(r1, r1) is None


def test_compare_records_matches_on_isin(record_factory):
    r1 = record_factory(ipo_id="ipo-1", slug="alpha-2005", company_name="Alpha Ltd", isin="INE001A01010")
    r2 = record_factory(ipo_id="ipo-2", slug="alpha-limited", company_name="Alpha Limited", isin="INE001A01010")
    match = compare_records(r1, r2)
    assert match is not None
    assert match.score == 0.98
    assert "exact_isin:INE001A01010" in match.reasons


def test_compare_records_distinct_companies_return_none(record_factory):
    r1 = record_factory(ipo_id="ipo-1", slug="alpha-2005", company_name="Alpha Ltd", open_date="2005-05-10")
    r2 = record_factory(ipo_id="ipo-2", slug="beta-2006", company_name="Beta Infra Ltd", open_date="2006-03-15")
    assert compare_records(r1, r2) is None


def test_find_duplicates_returns_unique_pairs(record_factory):
    r1 = record_factory(
        ipo_id="ipo-1",
        slug="alpha-2005",
        company_name="Alpha Corp Ltd",
        open_date="2005-05-10",
        isin="INE999A01010",
    )
    r2 = record_factory(
        ipo_id="ipo-2",
        slug="alpha-corp-2005",
        company_name="Alpha Corp Limited",
        open_date="2005-05-10",
        isin="INE999A01010",
    )
    r3 = record_factory(ipo_id="ipo-3", slug="gamma-2007", company_name="Gamma Ltd", open_date="2007-01-10")

    dups = find_duplicates([r1, r2, r3])
    assert len(dups) == 1
    assert {dups[0].ipo_id_a, dups[0].ipo_id_b} == {"ipo-1", "ipo-2"}


def test_normalize_company_key_strips_rhp_and_drhp(record_factory):
    assert normalize_company_key("Regaal Resources Limited RHP") == "regaal resources"
    assert normalize_company_key("All Time Plastics Limited DRHP") == "all time plastics"

    r1 = record_factory(
        ipo_id="ipo-1",
        slug="regaal-resources-limited-rhp",
        company_name="Regaal Resources Limited RHP",
        open_date="2025-08-12",
    )
    r2 = record_factory(
        ipo_id="ipo-2",
        slug="regaal-resources-limited",
        company_name="REGAAL RESOURCES LIMITED",
        open_date="2025-08-12",
    )
    match = compare_records(r1, r2)
    assert match is not None
    assert {match.ipo_id_a, match.ipo_id_b} == {"ipo-1", "ipo-2"}
