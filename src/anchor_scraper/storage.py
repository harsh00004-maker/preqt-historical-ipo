"""JSON + SQLite/PostgreSQL persistence for the Anchor Investor module."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlalchemy import create_engine, delete
from sqlalchemy.orm import Session

from .models import AnchorExtractionRecord
from .orm import AnchorBase, IpoAnchorInvestorRow, IpoAnchorSummaryRow
from .resolver import ensure_anchor_mapping_schema, resolve_investor_in_session

log = logging.getLogger(__name__)


def dump_anchor_json(record: AnchorExtractionRecord, out_dir: str | Path) -> Path:
    """Write the AnchorExtractionRecord to ``<out_dir>/<year>/<ipo_id>.json``."""
    year = record.summary.issue_year
    target_dir = Path(out_dir) / str(year) if year else Path(out_dir) / "unknown"
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / f"{record.summary.ipo_id}.json"
    path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
    return path


class AnchorStore:
    """SQLAlchemy persistence for ``ipo_anchor_summaries`` and ``ipo_anchor_investors``."""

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
        ensure_anchor_mapping_schema(self.engine)

    def save(self, record: AnchorExtractionRecord) -> None:
        """Persist IPO-level anchor summary and (when validated) investor rows."""
        summary = record.summary
        with Session(self.engine) as s:
            row = s.get(IpoAnchorSummaryRow, summary.ipo_id)
            if row is None:
                row = IpoAnchorSummaryRow(ipo_id=summary.ipo_id, company_name=summary.company_name, updated_at=record.updated_at)
                s.add(row)

            row.company_name = summary.company_name
            row.issue_year = summary.issue_year
            row.total_anchor_shares = summary.total_anchor_shares
            row.total_anchor_amount = summary.total_anchor_amount
            row.anchor_allocation_price = summary.anchor_allocation_price
            row.reported_investor_count = summary.reported_investor_count
            row.extracted_investor_count = summary.extracted_investor_count
            row.anchor_bidding_date = summary.anchor_bidding_date
            row.document_date = summary.document_date
            row.source = summary.source
            row.source_url = summary.source_url
            row.source_priority = summary.source_priority
            row.document_title = summary.document_title
            row.local_pdf_path = summary.local_pdf_path
            row.validation_status = record.validation_status
            row.validation_reasons = json.dumps(record.validation_reasons, ensure_ascii=False)
            row.updated_at = record.updated_at

            # Replace investor rows: only persist investor-level DB rows when validation passes.
            s.execute(delete(IpoAnchorInvestorRow).where(IpoAnchorInvestorRow.ipo_id == summary.ipo_id))
            if record.validation_status == "pass":
                for inv in record.investors:
                    anchor_investor_id = resolve_investor_in_session(
                        s, inv.normalized_investor_name or inv.investor_name
                    )
                    s.add(
                        IpoAnchorInvestorRow(
                            ipo_id=summary.ipo_id,
                            anchor_investor_id=anchor_investor_id,
                            sr_no=inv.sr_no,
                            investor_name=inv.investor_name,
                            normalized_investor_name=inv.normalized_investor_name,
                            shares_allocated=inv.shares_allocated,
                            allocation_price=inv.allocation_price,
                            allocation_amount=inv.allocation_amount,
                            percentage_of_anchor_portion=inv.percentage_of_anchor_portion,
                            anchor_bidding_date=inv.anchor_bidding_date,
                            source=inv.source,
                            source_url=inv.source_url,
                            document_date=inv.document_date,
                        )
                    )
            s.commit()

    def close(self) -> None:
        self.engine.dispose()
