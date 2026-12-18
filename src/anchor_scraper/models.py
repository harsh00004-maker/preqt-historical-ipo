"""Pydantic models for Anchor Investor extraction, validation, and JSON persistence."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

ValidationOutcome = Literal["pass", "review_required", "no_anchor_data"]


class AnchorDocumentCandidate(BaseModel):
    """Discovered official document candidate for an IPO."""

    model_config = ConfigDict(extra="forbid")

    ipo_id: str
    company_name: str
    source: str  # e.g. "bse_notice", "bse_basis", "bse_announcement", "rhp"
    priority: int  # 1=Anchor doc, 2=Basis of Allotment, 3=BSE announcement, 4=RHP/DRHP
    title: str
    url: str
    notice_no: Optional[str] = None
    document_date: Optional[str] = None
    page_url: Optional[str] = None


class AnchorInvestorEntry(BaseModel):
    """Single investor-wise Anchor allocation row."""

    model_config = ConfigDict(extra="forbid")

    ipo_id: str = ""
    sr_no: Optional[int] = None
    investor_name: str
    normalized_investor_name: str
    shares_allocated: Optional[float] = None
    allocation_price: Optional[float] = None
    allocation_amount: Optional[float] = None
    percentage_of_anchor_portion: Optional[float] = None
    anchor_bidding_date: Optional[str] = None
    source: str = "bse"
    source_url: Optional[str] = None
    document_date: Optional[str] = None


class AnchorIpoSummary(BaseModel):
    """IPO-level Anchor Investor allocation summary."""

    model_config = ConfigDict(extra="forbid")

    ipo_id: str
    company_name: str
    issue_year: Optional[int] = None
    isin: Optional[str] = None
    exchange_symbol: Optional[str] = None
    total_anchor_shares: Optional[float] = None
    total_anchor_amount: Optional[float] = None
    anchor_allocation_price: Optional[float] = None
    reported_investor_count: Optional[int] = None
    extracted_investor_count: int = 0
    anchor_bidding_date: Optional[str] = None
    document_date: Optional[str] = None
    source: str = "bse"
    source_url: Optional[str] = None
    source_priority: Optional[int] = None
    document_title: Optional[str] = None
    local_pdf_path: Optional[str] = None


class AnchorExtractionRecord(BaseModel):
    """Complete Anchor Investor JSON record for one IPO (saved in data/anchor_json/<year>/<ipo_id>.json)."""

    model_config = ConfigDict(extra="forbid")

    summary: AnchorIpoSummary
    investors: list[AnchorInvestorEntry] = Field(default_factory=list)
    validation_status: ValidationOutcome = "no_anchor_data"
    validation_reasons: list[str] = Field(default_factory=list)
    discovered_documents: list[AnchorDocumentCandidate] = Field(default_factory=list)
    updated_at: str = ""
