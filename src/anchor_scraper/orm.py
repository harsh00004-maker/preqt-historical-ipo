"""Standalone SQLAlchemy ORM tables for the Anchor Investor Scraper module."""
from __future__ import annotations

from typing import Optional

from sqlalchemy import Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class AnchorBase(DeclarativeBase):
    pass


class IpoAnchorSummaryRow(AnchorBase):
    """IPO-level Anchor Investor allocation summary & document provenance."""

    __tablename__ = "ipo_anchor_summaries"

    ipo_id: Mapped[str] = mapped_column(String, primary_key=True)
    company_name: Mapped[str] = mapped_column(String, index=True)
    issue_year: Mapped[Optional[int]] = mapped_column(Integer, index=True, nullable=True)
    total_anchor_shares: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    total_anchor_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    anchor_allocation_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    reported_investor_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    extracted_investor_count: Mapped[int] = mapped_column(Integer, default=0)
    anchor_bidding_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    document_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source: Mapped[str] = mapped_column(String, default="bse")
    source_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_priority: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    document_title: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    local_pdf_path: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    validation_status: Mapped[str] = mapped_column(String, index=True, default="no_anchor_data")
    validation_reasons: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[str] = mapped_column(String)


class AnchorInvestorRow(AnchorBase):
    """Canonical anchor investor entity (scheme-level) with parent group & type."""

    __tablename__ = "anchor_investors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    canonical_name: Mapped[str] = mapped_column(String, unique=True, index=True)
    parent_entity: Mapped[str] = mapped_column(String, index=True)
    investor_type: Mapped[str] = mapped_column(String, index=True, default="Other")
    review_status: Mapped[str] = mapped_column(String, default="auto")
    created_at: Mapped[str] = mapped_column(String)
    updated_at: Mapped[str] = mapped_column(String)


class AnchorInvestorAliasRow(AnchorBase):
    """Maps raw normalized investor names from PDFs to canonical anchor_investors."""

    __tablename__ = "anchor_investor_aliases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    raw_normalized_name: Mapped[str] = mapped_column(String, unique=True, index=True)
    anchor_investor_id: Mapped[int] = mapped_column(
        ForeignKey("anchor_investors.id", ondelete="CASCADE"), index=True
    )
    match_method: Mapped[str] = mapped_column(String, default="rule")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)


class IpoAnchorInvestorRow(AnchorBase):
    """Investor-level Anchor Investor allocation row."""

    __tablename__ = "ipo_anchor_investors"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ipo_id: Mapped[str] = mapped_column(
        ForeignKey("ipo_anchor_summaries.ipo_id", ondelete="CASCADE"), index=True
    )
    anchor_investor_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("anchor_investors.id", ondelete="SET NULL"), index=True, nullable=True
    )
    sr_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    investor_name: Mapped[str] = mapped_column(String)
    normalized_investor_name: Mapped[str] = mapped_column(String, index=True)
    shares_allocated: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    allocation_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    allocation_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    percentage_of_anchor_portion: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    anchor_bidding_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source: Mapped[str] = mapped_column(String, default="bse")
    source_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    document_date: Mapped[Optional[str]] = mapped_column(String, nullable=True)
