"""SQLAlchemy ORM table definitions for historical IPO & Merchant Banker storage."""
from __future__ import annotations

from typing import Optional

from sqlalchemy import Boolean, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class IpoRow(Base):
    __tablename__ = "ipo_records"

    ipo_id: Mapped[str] = mapped_column(String, primary_key=True)
    slug: Mapped[str] = mapped_column(String, index=True)
    company_name: Mapped[str] = mapped_column(String, index=True)
    board_type: Mapped[str] = mapped_column(String, index=True)
    issue_year: Mapped[Optional[int]] = mapped_column(Integer, index=True, nullable=True)
    isin: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    exchange_symbol: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    validation_status: Mapped[str] = mapped_column(String, index=True, default="unverified")
    sync_status: Mapped[str] = mapped_column(String, index=True, default="new")
    content_hash: Mapped[str] = mapped_column(String)
    first_seen_at: Mapped[str] = mapped_column(String)
    last_updated_at: Mapped[str] = mapped_column(String)
    valid: Mapped[bool] = mapped_column(Boolean, default=True)
    data: Mapped[str] = mapped_column(Text)  # full IpoRecord as JSON


class MerchantBankerRow(Base):
    __tablename__ = "merchant_bankers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    normalized_name: Mapped[str] = mapped_column(String, unique=True, index=True)
    sebi_registration_no: Mapped[Optional[str]] = mapped_column(String, index=True, nullable=True)
    website: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    review_status: Mapped[str] = mapped_column(String, default="pending_review")
    created_at: Mapped[str] = mapped_column(String)
    updated_at: Mapped[str] = mapped_column(String)


class IpoMerchantBankerRow(Base):
    __tablename__ = "ipo_merchant_bankers"
    __table_args__ = (
        UniqueConstraint("ipo_id", "raw_name", "source", name="uq_ipo_mb_raw_source"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ipo_id: Mapped[str] = mapped_column(ForeignKey("ipo_records.ipo_id", ondelete="CASCADE"), index=True)
    merchant_banker_id: Mapped[int] = mapped_column(
        ForeignKey("merchant_bankers.id", ondelete="CASCADE"), index=True
    )
    raw_name: Mapped[str] = mapped_column(String)
    role: Mapped[str] = mapped_column(String, default="BRLM")
    source: Mapped[str] = mapped_column(String, index=True)
    source_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_identifier: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    review_status: Mapped[str] = mapped_column(String, default="pending_review")


class IpoSourceRow(Base):
    __tablename__ = "ipo_sources"
    __table_args__ = (
        UniqueConstraint("ipo_id", "source", "source_identifier", name="uq_ipo_source_ident"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ipo_id: Mapped[str] = mapped_column(ForeignKey("ipo_records.ipo_id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String, index=True)
    source_url: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_identifier: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    raw_payload_path: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    fetched_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)


class DuplicateCandidateRow(Base):
    __tablename__ = "duplicate_candidates"
    __table_args__ = (
        UniqueConstraint("ipo_id_a", "ipo_id_b", name="uq_dup_pair"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ipo_id_a: Mapped[str] = mapped_column(ForeignKey("ipo_records.ipo_id", ondelete="CASCADE"), index=True)
    ipo_id_b: Mapped[str] = mapped_column(ForeignKey("ipo_records.ipo_id", ondelete="CASCADE"), index=True)
    match_score: Mapped[float] = mapped_column(Float)
    match_reasons: Mapped[str] = mapped_column(Text)  # JSON list of reasons
    status: Mapped[str] = mapped_column(String, default="pending", index=True)
    created_at: Mapped[str] = mapped_column(String)


class YearRunRow(Base):
    __tablename__ = "year_runs"

    year: Mapped[int] = mapped_column(Integer, primary_key=True)
    discovered_count: Mapped[int] = mapped_column(Integer, default=0)
    processed_count: Mapped[int] = mapped_column(Integer, default=0)
    success_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    missing_count: Mapped[int] = mapped_column(Integer, default=0)
    validation_status: Mapped[str] = mapped_column(String, default="UNVERIFIED")
    status: Mapped[str] = mapped_column(String, default="PENDING")  # PENDING|PARTIAL|COMPLETE|FAILED
    last_run: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class DealSyncRow(Base):
    """Tracks synchronization between historical PostgreSQL and Preqt deals."""

    __tablename__ = "deals_sync"

    slug: Mapped[str] = mapped_column(String, primary_key=True)
    ipo_id: Mapped[str] = mapped_column(String, index=True)
    deal_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    last_step: Mapped[int] = mapped_column(Integer, default=0)
    sync_status: Mapped[str] = mapped_column(String, default="new", index=True)
    last_synced_hash: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    updated_at: Mapped[str] = mapped_column(String)
