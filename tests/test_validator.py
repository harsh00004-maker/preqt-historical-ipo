"""Unit tests for cross-source validation and conflict detection."""
from __future__ import annotations

from preqt_historical.merchant_banker import build_assignment
from preqt_historical.validator import check_cross_source_conflict, validate_record


def test_validate_record_verified_with_two_sources(record_factory):
    rec = record_factory(
        open_date="2005-05-10",
        issue_size_cr=120.0,
        sources=["nse", "sebi"],
        bankers=[build_assignment("JM Financial Limited", source="nse")],
    )
    assert validate_record(rec) == "verified"
    assert rec.validation_status == "verified"


def test_validate_record_single_source_or_partial_fields_accepted(record_factory):
    rec = record_factory(open_date="2005-05-10", issue_size_cr=120.0, sources=["sebi"])
    assert validate_record(rec) == "verified"

    rec_min = record_factory(issue_size_cr=120.0, sources=["bse"])
    assert validate_record(rec_min) == "verified"


def test_validate_record_failed_when_invalid(record_factory):
    rec = record_factory(open_date="2005-05-10", issue_size_cr=120.0, valid=False)
    assert validate_record(rec) == "failed"


def test_conflict_detection_marks_conflicting(record_factory):
    rec = record_factory(open_date="2005-05-10", issue_size_cr=120.0, sources=["nse", "sebi"])
    assert check_cross_source_conflict(rec, "open_date", "2005-05-10", "2005-05-10", "sebi") is False
    assert check_cross_source_conflict(rec, "open_date", "2005-05-10", "2005-05-12", "sebi") is True
    assert validate_record(rec) == "conflicting"
