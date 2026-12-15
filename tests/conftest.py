"""Shared pytest fixtures for preqt-historical-ipo unit tests."""
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from preqt_historical.models import (
    BoardType,
    IpoRecord,
    MerchantBankerAssignment,
    Money,
    Provenanced,
    SourceName,
    SourceReference,
)
from preqt_historical.storage import RecordStore


def make_record(
    *,
    ipo_id: str = "ipo-test-2005",
    slug: str = "test-company-2005",
    company_name: str = "Test Company Limited",
    board_type: BoardType = BoardType.MAINBOARD,
    isin: str | None = None,
    exchange_symbol: str | None = None,
    open_date: str | None = None,
    issue_size_cr: float | None = None,
    price_high: float | None = None,
    sources: list[SourceName] | None = None,
    bankers: list[MerchantBankerAssignment] | None = None,
    valid: bool = True,
) -> IpoRecord:
    """Build a minimal ``IpoRecord`` for unit tests."""
    now = "2026-12-11T12:00:00+00:00"
    src_list = sources or ["nse"]
    return IpoRecord(
        ipo_id=ipo_id,
        slug=slug,
        company_name=company_name,
        detail_url=f"https://{src_list[0]}.example/{slug}",
        board_type=board_type,
        isin=isin,
        exchange_symbol=exchange_symbol,
        open_date=Provenanced(value=open_date) if open_date else Provenanced(),
        issue_size_total=(
            Provenanced(value=Money(amount=issue_size_cr * 1e7, raw=f"Rs. {issue_size_cr} Cr"))
            if issue_size_cr is not None
            else Provenanced()
        ),
        price_band_high=Provenanced(value=price_high) if price_high is not None else Provenanced(),
        source_references=[
            SourceReference(
                source=s,
                source_url=f"https://{s}.example/{slug}",
                source_identifier=f"{s}-{slug}",
            )
            for s in src_list
        ],
        merchant_banker_assignments=bankers or [],
        valid=valid,
        first_seen_at=now,
        last_updated_at=now,
        scraped_at=now,
    )


@pytest.fixture()
def record_factory():
    """Return a factory function that builds minimal ``IpoRecord`` objects."""
    return make_record


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[RecordStore]:
    """Provide an isolated SQLite-backed ``RecordStore`` per test."""
    s = RecordStore(tmp_path / "test.sqlite")
    try:
        yield s
    finally:
        s.close()
