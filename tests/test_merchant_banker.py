"""Unit tests for merchant banker normalization, splitting, and assignment."""
from __future__ import annotations

from preqt_historical.merchant_banker import (
    build_assignment,
    normalize_merchant_banker_name,
    split_merchant_bankers,
)


def test_normalize_verified_alias():
    norm, status, conf = normalize_merchant_banker_name("JM Financial Consultants Pvt. Ltd.")
    assert norm == "JM Financial Limited"
    assert status == "verified"
    assert conf == 0.98


def test_normalize_unverified_candidate():
    norm, status, conf = normalize_merchant_banker_name("ABC Capital Ltd.")
    assert norm == "ABC Capital Limited"
    assert status == "pending_review"
    assert conf < 1.0


def test_split_merchant_bankers_deduplicates_and_strips():
    raw = "1. JM Financial Limited, ICICI Securities Limited; Axis Capital\nJM Financial Limited\nN/A"
    assert split_merchant_bankers(raw) == [
        "JM Financial Limited",
        "ICICI Securities Limited",
        "Axis Capital",
    ]


def test_build_assignment_populates_sebi_reg_for_verified():
    assignment = build_assignment("JM Financial Consultants Pvt. Ltd.", source="sebi")
    assert assignment.normalized_name == "JM Financial Limited"
    assert assignment.review_status == "verified"
    assert assignment.sebi_registration_no == "INM000010361"
    assert assignment.source == "sebi"
