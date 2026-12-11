"""PostgreSQL-first (SQLite-compatible) persistence for historical IPO restoration.

Preserves the exact ``ipo_records`` table and ``dump_json`` convention from
``preqt_ipo.storage`` while adding normalized relational tables for:
  - ``merchant_bankers`` & ``ipo_merchant_bankers`` (many-to-many BRLM mapping)
  - ``ipo_sources`` (per-source traceability + raw payload path)
  - ``duplicate_candidates`` (multi-attribute duplicate review queue)
  - ``year_runs`` (independent per-year state & completeness tracking)
  - ``deals_sync`` (future Preqt migration & synchronization tracking)
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import (
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .models import IpoRecord

log = logging.getLogger(__name__)

_HASH_EXCLUDE = {
    "content_hash",
    "first_seen_at",
    "last_updated_at",
    "scraped_at",
    "valid",
    "validation_errors",
}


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


def compute_content_hash(record: IpoRecord) -> str:
    """Stable hash over substantive fields (sorted keys, bookkeeping excluded)."""
    payload = record.model_dump(mode="json")
    for k in _HASH_EXCLUDE:
        payload.pop(k, None)
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _infer_issue_year(record: IpoRecord) -> Optional[int]:
    if record.issue_year:
        return record.issue_year
    for slot in (record.open_date, record.listing_date, record.close_date):
        val = getattr(slot, "value", None)
        if isinstance(val, str) and len(val) >= 4 and val[:4].isdigit():
            return int(val[:4])
    return None


class RecordStore:
    """SQLAlchemy-backed store supporting PostgreSQL (primary) and SQLite."""

    def __init__(self, db_url_or_path: str | Path):
        url = str(db_url_or_path)
        if "://" not in url:
            Path(url).parent.mkdir(parents=True, exist_ok=True)
            url = f"sqlite:///{url}"
        elif url.startswith("sqlite:///"):
            db_file = url.removeprefix("sqlite:///")
            if db_file and db_file != ":memory:":
                Path(db_file).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url, pool_pre_ping=True)
        Base.metadata.create_all(self.engine)

    def _get_or_create_mb(
        self,
        s: Session,
        normalized_name: str,
        sebi_reg: Optional[str],
        website: Optional[str],
        review_status: str,
        now_iso: str,
    ) -> MerchantBankerRow:
        mb = s.scalar(
            select(MerchantBankerRow).where(MerchantBankerRow.normalized_name == normalized_name)
        )
        if mb is None:
            mb = MerchantBankerRow(
                normalized_name=normalized_name,
                sebi_registration_no=sebi_reg,
                website=website,
                review_status=review_status,
                created_at=now_iso,
                updated_at=now_iso,
            )
            s.add(mb)
            s.flush()
        else:
            changed = False
            if sebi_reg and not mb.sebi_registration_no:
                mb.sebi_registration_no = sebi_reg
                changed = True
            if website and not mb.website:
                mb.website = website
                changed = True
            if review_status == "verified" and mb.review_status != "verified":
                mb.review_status = "verified"
                changed = True
            if changed:
                mb.updated_at = now_iso
        return mb

    def _sync_relations(self, s: Session, record: IpoRecord, now_iso: str) -> None:
        # Refresh merchant banker links idempotently
        s.execute(delete(IpoMerchantBankerRow).where(IpoMerchantBankerRow.ipo_id == record.ipo_id))
        seen_mb_keys: set[tuple[str, str]] = set()

        assignments = list(record.merchant_banker_assignments or [])
        if not assignments and record.lead_managers and record.lead_managers.value:
            from .merchant_banker import normalize_merchant_banker_name

            for raw in record.lead_managers.value:
                if not raw or not raw.strip():
                    continue
                norm, status, conf = normalize_merchant_banker_name(raw)
                assignments.append(
                    {
                        "raw_name": raw.strip(),
                        "normalized_name": norm,
                        "role": "BRLM",
                        "sebi_registration_no": None,
                        "website": None,
                        "source": record.lead_managers.source,
                        "source_url": None,
                        "source_identifier": None,
                        "review_status": status,
                        "confidence": conf,
                    }
                )

        for item in assignments:
            get = (lambda k, d=None: item.get(k, d)) if isinstance(item, dict) else (lambda k, d=None: getattr(item, k, d))
            raw_name = (get("raw_name") or "").strip()
            if not raw_name:
                continue
            source = str(get("source") or "sebi")
            dedup_key = (raw_name.lower(), source)
            if dedup_key in seen_mb_keys:
                continue
            seen_mb_keys.add(dedup_key)

            norm_name = (get("normalized_name") or raw_name).strip()
            review_status = str(get("review_status") or "pending_review")
            mb = self._get_or_create_mb(
                s,
                normalized_name=norm_name,
                sebi_reg=get("sebi_registration_no"),
                website=get("website"),
                review_status=review_status,
                now_iso=now_iso,
            )
            s.add(
                IpoMerchantBankerRow(
                    ipo_id=record.ipo_id,
                    merchant_banker_id=mb.id,
                    raw_name=raw_name,
                    role=str(get("role") or "BRLM"),
                    source=source,
                    source_url=get("source_url"),
                    source_identifier=get("source_identifier"),
                    confidence=float(get("confidence") or 1.0),
                    review_status=review_status,
                )
            )

        # Refresh source references idempotently
        s.execute(delete(IpoSourceRow).where(IpoSourceRow.ipo_id == record.ipo_id))
        seen_src: set[tuple[str, Optional[str]]] = set()
        for ref in record.source_references or []:
            key = (ref.source, ref.source_identifier)
            if key in seen_src:
                continue
            seen_src.add(key)
            s.add(
                IpoSourceRow(
                    ipo_id=record.ipo_id,
                    source=ref.source,
                    source_url=ref.source_url,
                    source_identifier=ref.source_identifier,
                    raw_payload_path=ref.raw_payload_path,
                    fetched_at=ref.fetched_at,
                )
            )

    def upsert(self, record: IpoRecord, *, now_iso: str) -> str:
        """Insert or update by ipo_id. Returns 'created' | 'updated' | 'unchanged'."""
        issue_year = _infer_issue_year(record)
        if issue_year and not record.issue_year:
            record.issue_year = issue_year

        new_hash = compute_content_hash(record)
        board_str = str(
            record.board_type.value if hasattr(record.board_type, "value") else record.board_type
        )
        with Session(self.engine) as s:
            row = s.get(IpoRow, record.ipo_id)
            if row is None:
                record.first_seen_at = now_iso
                record.last_updated_at = now_iso
                record.content_hash = new_hash
                s.add(
                    IpoRow(
                        ipo_id=record.ipo_id,
                        slug=record.slug,
                        company_name=record.company_name,
                        board_type=board_str,
                        issue_year=issue_year,
                        isin=record.isin,
                        exchange_symbol=record.exchange_symbol,
                        validation_status=record.validation_status,
                        sync_status="new",
                        content_hash=new_hash,
                        first_seen_at=now_iso,
                        last_updated_at=now_iso,
                        valid=record.valid,
                        data=record.model_dump_json(),
                    )
                )
                s.flush()
                self._sync_relations(s, record, now_iso)
                s.commit()
                return "created"

            if row.content_hash == new_hash:
                return "unchanged"

            record.first_seen_at = row.first_seen_at
            record.last_updated_at = now_iso
            record.content_hash = new_hash
            row.slug = record.slug
            row.company_name = record.company_name
            row.board_type = board_str
            row.issue_year = issue_year
            row.isin = record.isin
            row.exchange_symbol = record.exchange_symbol
            row.validation_status = record.validation_status
            if row.sync_status == "synced":
                row.sync_status = "changed"
            row.content_hash = new_hash
            row.last_updated_at = now_iso
            row.valid = record.valid
            row.data = record.model_dump_json()
            self._sync_relations(s, record, now_iso)
            s.commit()
            return "updated"

    def get_record(self, ipo_id: str) -> Optional[IpoRecord]:
        with Session(self.engine) as s:
            row = s.get(IpoRow, ipo_id)
            if not row:
                return None
            return IpoRecord.model_validate_json(row.data)

    def get_records_by_year(self, year: int) -> list[IpoRecord]:
        with Session(self.engine) as s:
            rows = s.scalars(select(IpoRow).where(IpoRow.issue_year == year)).all()
            return [IpoRecord.model_validate_json(r.data) for r in rows]

    def get_all_records(self) -> list[IpoRecord]:
        with Session(self.engine) as s:
            rows = s.scalars(select(IpoRow)).all()
            return [IpoRecord.model_validate_json(r.data) for r in rows]

    def query_by_merchant_banker(self, query: str) -> list[dict[str, Any]]:
        """Return year-ordered IPOs managed by a Merchant Banker (partial case-insensitive match)."""
        pattern = f"%{query.strip().lower()}%"
        with Session(self.engine) as s:
            stmt = (
                select(
                    IpoRow.issue_year,
                    IpoRow.ipo_id,
                    IpoRow.company_name,
                    IpoRow.board_type,
                    MerchantBankerRow.normalized_name,
                    IpoMerchantBankerRow.raw_name,
                    IpoMerchantBankerRow.role,
                    IpoMerchantBankerRow.source,
                    IpoMerchantBankerRow.source_url,
                    IpoMerchantBankerRow.review_status,
                )
                .join(IpoMerchantBankerRow, IpoRow.ipo_id == IpoMerchantBankerRow.ipo_id)
                .join(MerchantBankerRow, IpoMerchantBankerRow.merchant_banker_id == MerchantBankerRow.id)
                .where(
                    MerchantBankerRow.normalized_name.ilike(pattern)
                    | IpoMerchantBankerRow.raw_name.ilike(pattern)
                )
                .order_by(IpoRow.issue_year.asc(), IpoRow.company_name.asc())
            )
            return [dict(r._mapping) for r in s.execute(stmt).all()]

    def record_duplicate_candidate(
        self,
        ipo_id_a: str,
        ipo_id_b: str,
        match_score: float,
        reasons: list[str],
        now_iso: str,
    ) -> bool:
        a, b = sorted((ipo_id_a, ipo_id_b))
        if a == b:
            return False
        with Session(self.engine) as s:
            existing = s.scalar(
                select(DuplicateCandidateRow).where(
                    DuplicateCandidateRow.ipo_id_a == a,
                    DuplicateCandidateRow.ipo_id_b == b,
                )
            )
            if existing:
                return False
            s.add(
                DuplicateCandidateRow(
                    ipo_id_a=a,
                    ipo_id_b=b,
                    match_score=match_score,
                    match_reasons=json.dumps(reasons),
                    status="pending",
                    created_at=now_iso,
                )
            )
            s.commit()
            return True

    def upsert_year_run(
        self,
        year: int,
        *,
        discovered_count: int,
        processed_count: int,
        success_count: int,
        failed_count: int,
        duplicate_count: int,
        missing_count: int,
        validation_status: str,
        status: str,
        last_run: str,
        notes: Optional[str] = None,
    ) -> None:
        with Session(self.engine) as s:
            row = s.get(YearRunRow, year)
            if row is None:
                row = YearRunRow(year=year)
                s.add(row)
            row.discovered_count = discovered_count
            row.processed_count = processed_count
            row.success_count = success_count
            row.failed_count = failed_count
            row.duplicate_count = duplicate_count
            row.missing_count = missing_count
            row.validation_status = validation_status
            row.status = status
            row.last_run = last_run
            row.notes = notes
            s.commit()

    def get_year_run(self, year: int) -> Optional[YearRunRow]:
        with Session(self.engine) as s:
            return s.get(YearRunRow, year)

    def list_year_runs(self) -> list[YearRunRow]:
        with Session(self.engine) as s:
            return list(s.scalars(select(YearRunRow).order_by(YearRunRow.year.asc())))

    def close(self) -> None:
        self.engine.dispose()


def dump_json(record: IpoRecord, out_dir: str | Path) -> Path:
    """Write the full canonical record to ``<out_dir>/<ipo_id>.json``."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{record.ipo_id}.json"
    path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    return path


def save_raw_payload(
    raw_dir: str | Path,
    source: str,
    year: int,
    identifier: str,
    content: str | bytes,
    ext: str = "json",
) -> Path:
    """Persist raw source data under ``<raw_dir>/<source>/<year>/<identifier>.<ext>``."""
    safe_id = "".join(c if c.isalnum() or c in "-_." else "_" for c in identifier)[:120]
    target_dir = Path(raw_dir) / source / str(year)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{safe_id}.{ext}"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path
