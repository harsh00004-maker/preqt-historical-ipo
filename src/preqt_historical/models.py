"""IPO scraper canonical data models.

This module defines the canonical schema for IPO data scraped from
chittorgarh.com, with a DRHP/RHP prospectus PDF fallback that fills gaps.

Provenance policy
-----------------
Every gap-fillable field is wrapped in :class:`Provenanced`, which records:
  * where the value came from ("detail_page", "drhp", "rhp", "derived"),
  * the PDF page it was extracted from (when sourced from a prospectus), and
  * a confidence score.

This lets the pipeline distinguish a value scraped from the detail page from
one recovered from the prospectus, and lets us audit / re-derive later.

Validation policy
-----------------
Validation MUST NEVER drop data. A record that fails business validation is
still fully constructable; it is simply flagged ``valid=False`` and the
reasons are appended to ``validation_errors``. Use :meth:`IpoRecord.build`
to construct records leniently — it never raises on bad field values, falling
back to ``model_construct`` so partially-scraped or malformed records survive
to the persistence layer for inspection rather than being discarded.

Date handling
-------------
All date/datetime bookkeeping fields are plain ISO strings. Parsing and
normalization happen in the normalize layer, not here.

Only the standard library and pydantic are imported.
"""

from __future__ import annotations

from enum import Enum
from typing import (
    Any,
    Dict,
    Generic,
    List,
    Literal,
    Optional,
    TypeVar,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

__all__ = [
    # Provenance
    "Provenanced",
    "SourceName",
    # Enums / literals
    "BoardType",
    "IpoStatus",
    "IssueType",
    "Exchange",
    # Value submodels
    "Money",
    # Section submodels
    "FinancialRow",
    "LotTier",
    "SubscriptionRow",
    "AnchorInvestor",
    "ObjectOfIssue",
    "Document",
    "Conflict",
    "SourceReference",
    "MerchantBankerAssignment",
    "ValidationStatus",
    # Main record
    "IpoRecord",
]


# ---------------------------------------------------------------------------
# Provenance wrapper
# ---------------------------------------------------------------------------

T = TypeVar("T")

# Allowed source identifiers. Kept as a Literal (not an Enum) so it serializes
# as a plain string and is trivial to construct from scraper code.
SourceName = Literal[
    "detail_page",
    "drhp",
    "rhp",
    "derived",
    "nse",
    "sebi",
    "bse",
    "aibi",
    "merchant_banker_site",
    "chittorgarh",
]

ValidationStatus = Literal[
    "verified",
    "partially_verified",
    "unverified",
    "conflicting",
    "failed",
]


class Provenanced(BaseModel, Generic[T]):
    """A value plus where it came from.

    Wrap any field that can be filled either from the detail page or recovered
    from a prospectus PDF. ``value`` may be ``None`` when nothing was found
    (the record still carries the slot so the gap-filler knows what to look
    for, and ``still_missing`` can be computed).
    """

    model_config = ConfigDict(extra="forbid")

    value: Optional[T] = None
    source: SourceName = "detail_page"
    # PDF page number when the value was extracted from a prospectus.
    source_page: Optional[int] = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)

    # -- convenience constructors -------------------------------------------

    @classmethod
    def from_detail(
        cls,
        value: Optional[T],
        confidence: float = 1.0,
    ) -> "Provenanced[T]":
        """Build a value sourced from the chittorgarh detail page."""
        return cls(value=value, source="detail_page", confidence=confidence)

    @classmethod
    def from_pdf(
        cls,
        value: Optional[T],
        source: SourceName = "drhp",
        source_page: Optional[int] = None,
        confidence: float = 1.0,
    ) -> "Provenanced[T]":
        """Build a value recovered from a DRHP/RHP prospectus PDF."""
        return cls(
            value=value,
            source=source,
            source_page=source_page,
            confidence=confidence,
        )

    @classmethod
    def derived(
        cls,
        value: Optional[T],
        confidence: float = 1.0,
    ) -> "Provenanced[T]":
        """Build a value computed from other fields (not directly scraped)."""
        return cls(value=value, source="derived", confidence=confidence)

    @classmethod
    def empty(cls) -> "Provenanced[T]":
        """An unfilled slot (value=None) defaulting to detail_page provenance."""
        return cls(value=None, source="detail_page", confidence=0.0)

    @property
    def is_present(self) -> bool:
        return self.value is not None


# ---------------------------------------------------------------------------
# Enums & literals
# ---------------------------------------------------------------------------


class BoardType(str, Enum):
    MAINBOARD = "mainboard"
    SME = "sme"
    UNKNOWN = "unknown"


class IpoStatus(str, Enum):
    UPCOMING = "upcoming"
    OPEN = "open"
    CLOSED = "closed"
    LISTED = "listed"
    UNKNOWN = "unknown"


class IssueType(str, Enum):
    BOOK_BUILT = "book_built"
    FIXED_PRICE = "fixed_price"
    UNKNOWN = "unknown"


# Exchanges a stock can list on. Literal keeps serialization clean; the SME
# platforms are distinct from the main boards.
Exchange = Literal["BSE", "NSE", "BSE_SME", "NSE_EMERGE"]


# ---------------------------------------------------------------------------
# Value submodels
# ---------------------------------------------------------------------------


class Money(BaseModel):
    """A monetary amount in rupees, preserving the raw scraped string.

    We keep both the parsed ``amount`` (rupees, float) and the ``raw`` string
    (e.g. "Rs. 1,200.50 Cr") because Indian IPO disclosures mix crores/lakhs
    and formatting; the raw string is the audit trail if parsing is wrong.
    Money fields on the record are wrapped as ``Provenanced[Money]``.
    """

    model_config = ConfigDict(extra="forbid")

    amount: Optional[float] = None  # rupees
    raw: Optional[str] = None


# ---------------------------------------------------------------------------
# Section submodels (structured tables from the brief)
# ---------------------------------------------------------------------------


class FinancialRow(BaseModel):
    """One cell of the restated-financials table (period x metric)."""

    model_config = ConfigDict(extra="forbid")

    period: str  # e.g. "FY2023", "9M FY2024"
    metric: str  # e.g. "Revenue", "PAT", "Net Worth"
    value: Optional[float] = None
    raw: Optional[str] = None


class LotTier(BaseModel):
    """One row of the lot-size / application table (Retail, sHNI, bHNI...)."""

    model_config = ConfigDict(extra="forbid")

    category: str
    min_lots: Optional[int] = None
    min_shares: Optional[int] = None
    min_amount: Optional[float] = None
    max_lots: Optional[int] = None
    max_shares: Optional[int] = None
    max_amount: Optional[float] = None


class SubscriptionRow(BaseModel):
    """Subscription multiple for one investor category at a point in time."""

    model_config = ConfigDict(extra="forbid")

    category: str  # e.g. "QIB", "NII", "Retail", "Total"
    multiple: Optional[float] = None  # times subscribed
    as_of: Optional[str] = None  # ISO timestamp string


class AnchorInvestor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    allocation: Optional[float] = None  # rupees or shares per source; raw kept upstream


class ObjectOfIssue(BaseModel):
    """A stated use of proceeds."""

    model_config = ConfigDict(extra="forbid")

    purpose: str
    amount: Optional[float] = None  # rupees


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: str  # e.g. "DRHP", "RHP", "Prospectus", "Anchor"
    url: str


class Conflict(BaseModel):
    """Recorded when the detail page and the DRHP disagree on a field."""

    model_config = ConfigDict(extra="forbid")

    field: str
    detail_page_value: Optional[str] = None
    drhp_value: Optional[str] = None
    note: Optional[str] = None


class SourceReference(BaseModel):
    """Traceability record linking an IPO to a source URL, identifier, and raw file."""

    model_config = ConfigDict(extra="forbid")

    source: SourceName
    source_url: Optional[str] = None
    source_identifier: Optional[str] = None
    raw_payload_path: Optional[str] = None
    fetched_at: Optional[str] = None


class MerchantBankerAssignment(BaseModel):
    """Normalized + raw Merchant Banker / BRLM link with full source traceability."""

    model_config = ConfigDict(extra="forbid")

    raw_name: str
    normalized_name: Optional[str] = None
    role: str = "BRLM"
    sebi_registration_no: Optional[str] = None
    website: Optional[str] = None
    source: SourceName = "sebi"
    source_url: Optional[str] = None
    source_identifier: Optional[str] = None
    review_status: Literal["verified", "pending_review", "unresolved"] = "pending_review"
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)


# ---------------------------------------------------------------------------
# Main record
# ---------------------------------------------------------------------------


class IpoRecord(BaseModel):
    """Canonical IPO record.

    Construction policy: NEVER drop data. Prefer :meth:`build` over the normal
    constructor — it validates leniently and, on any validation failure, falls
    back to ``model_construct`` so the record is still produced with
    ``valid=False`` and ``validation_errors`` populated.
    """

    # extra="allow" is deliberate: scrapers may stash unexpected keys rather
    # than lose them. Canonical unmapped labels still belong in ``extras``.
    model_config = ConfigDict(extra="allow", validate_assignment=False)

    # ====================================================================
    # Identity & meta  (always from discovery / detail page — plain fields)
    # ====================================================================
    ipo_id: str
    company_name: str
    slug: str
    detail_url: str
    board_type: BoardType = BoardType.UNKNOWN
    scraped_at: str  # ISO string; parsing happens in the normalize layer

    # ====================================================================
    # Core IPO details  (gap-fillable — Provenanced)
    # ====================================================================
    status: Provenanced[IpoStatus] = Field(default_factory=Provenanced)
    issue_type: Provenanced[IssueType] = Field(default_factory=Provenanced)
    open_date: Provenanced[str] = Field(default_factory=Provenanced)  # ISO
    close_date: Provenanced[str] = Field(default_factory=Provenanced)  # ISO
    allotment_date: Provenanced[str] = Field(default_factory=Provenanced)  # ISO
    refund_date: Provenanced[str] = Field(default_factory=Provenanced)  # ISO
    credit_date: Provenanced[str] = Field(default_factory=Provenanced)  # ISO
    listing_date: Provenanced[str] = Field(default_factory=Provenanced)  # ISO
    price_band_low: Provenanced[float] = Field(default_factory=Provenanced)  # rupees/share
    price_band_high: Provenanced[float] = Field(default_factory=Provenanced)  # rupees/share
    face_value: Provenanced[float] = Field(default_factory=Provenanced)  # rupees/share
    lot_size: Provenanced[int] = Field(default_factory=Provenanced)  # shares
    # Issue sizes as Money (parsed rupees + raw string), wrapped in Provenanced.
    issue_size_total: Provenanced[Money] = Field(default_factory=Provenanced)
    fresh_issue_size: Provenanced[Money] = Field(default_factory=Provenanced)
    offer_for_sale_size: Provenanced[Money] = Field(default_factory=Provenanced)
    listed_at: Provenanced[List[Exchange]] = Field(default_factory=Provenanced)

    # ====================================================================
    # Reservation / category split  (shares or % per category)
    # ====================================================================
    qib_reservation: Provenanced[float] = Field(default_factory=Provenanced)
    nii_reservation: Provenanced[float] = Field(default_factory=Provenanced)
    retail_reservation: Provenanced[float] = Field(default_factory=Provenanced)
    employee_reservation: Provenanced[float] = Field(default_factory=Provenanced)
    other_reservation: Provenanced[float] = Field(default_factory=Provenanced)

    # ====================================================================
    # Lot-size / application table  (structured rows)
    # ====================================================================
    lot_tiers: Provenanced[List[LotTier]] = Field(default_factory=Provenanced)

    # ====================================================================
    # Anchor investors
    # ====================================================================
    anchor_total: Provenanced[Money] = Field(default_factory=Provenanced)
    anchor_investors: Provenanced[List[AnchorInvestor]] = Field(
        default_factory=Provenanced
    )

    # ====================================================================
    # Subscription status
    # ====================================================================
    subscription_overall: Provenanced[float] = Field(default_factory=Provenanced)
    subscription_rows: Provenanced[List[SubscriptionRow]] = Field(
        default_factory=Provenanced
    )

    # ====================================================================
    # GMP (grey market premium)
    # ====================================================================
    gmp_value: Provenanced[float] = Field(default_factory=Provenanced)  # rupees
    gmp_as_of: Provenanced[str] = Field(default_factory=Provenanced)  # ISO

    # ====================================================================
    # Promoter & holding
    # ====================================================================
    promoters: Provenanced[List[str]] = Field(default_factory=Provenanced)
    pre_issue_promoter_holding: Provenanced[float] = Field(
        default_factory=Provenanced
    )  # percent
    post_issue_promoter_holding: Provenanced[float] = Field(
        default_factory=Provenanced
    )  # percent

    # ====================================================================
    # Objects of the issue
    # ====================================================================
    objects_of_issue: Provenanced[List[ObjectOfIssue]] = Field(
        default_factory=Provenanced
    )

    # ====================================================================
    # Company info
    # ====================================================================
    company_about: Provenanced[str] = Field(default_factory=Provenanced)
    incorporation_year: Provenanced[int] = Field(default_factory=Provenanced)
    registered_office: Provenanced[str] = Field(default_factory=Provenanced)
    company_website: Provenanced[str] = Field(default_factory=Provenanced)
    industry: Provenanced[str] = Field(default_factory=Provenanced)

    # ====================================================================
    # Financials  (restated table)
    # ====================================================================
    financials: Provenanced[List[FinancialRow]] = Field(default_factory=Provenanced)

    # ====================================================================
    # Intermediaries
    # ====================================================================
    lead_managers: Provenanced[List[str]] = Field(default_factory=Provenanced)
    registrar: Provenanced[str] = Field(default_factory=Provenanced)
    market_maker: Provenanced[str] = Field(default_factory=Provenanced)  # SME issues

    # ====================================================================
    # Listing & performance
    # ====================================================================
    issue_price_final: Provenanced[float] = Field(default_factory=Provenanced)  # rupees
    listing_price: Provenanced[float] = Field(default_factory=Provenanced)  # rupees
    listing_gain_pct: Provenanced[float] = Field(default_factory=Provenanced)  # percent
    listing_day_close: Provenanced[float] = Field(default_factory=Provenanced)  # rupees

    # ====================================================================
    # Reviews / recommendation
    # ====================================================================
    recommendation: Provenanced[str] = Field(default_factory=Provenanced)  # Subscribe/Avoid
    review_summary: Provenanced[str] = Field(default_factory=Provenanced)

    # ====================================================================
    # Documents
    # ====================================================================
    documents: Provenanced[List[Document]] = Field(default_factory=Provenanced)

    # ====================================================================
    # Historical traceability & validation (additive, Preqt-compatible)
    # ====================================================================
    issue_year: Optional[int] = None
    isin: Optional[str] = None
    exchange_symbol: Optional[str] = None
    validation_status: ValidationStatus = "unverified"
    source_references: List[SourceReference] = Field(default_factory=list)
    merchant_banker_assignments: List[MerchantBankerAssignment] = Field(default_factory=list)

    # ====================================================================
    # Bookkeeping  (never affects data retention)
    # ====================================================================
    extras: Dict[str, str] = Field(default_factory=dict)
    still_missing: List[str] = Field(default_factory=list)
    conflicts: List[Conflict] = Field(default_factory=list)
    first_seen_at: Optional[str] = None  # ISO
    last_updated_at: Optional[str] = None  # ISO
    content_hash: Optional[str] = None
    valid: bool = True
    validation_errors: List[str] = Field(default_factory=list)

    # -- light hygiene validators (do not raise on data; just tidy) ---------

    @field_validator("ipo_id", "company_name", "slug", "detail_url")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        # Identity fields must be non-empty strings; strip whitespace.
        if v is None or str(v).strip() == "":
            raise ValueError("identity field must be a non-empty string")
        return str(v).strip()

    @model_validator(mode="after")
    def _check_price_band(self) -> "IpoRecord":
        """Flag (do not reject) an inverted price band.

        Lenient: records the issue in ``validation_errors`` and sets
        ``valid=False`` rather than raising, honoring the no-drop policy.
        """
        lo = self.price_band_low.value
        hi = self.price_band_high.value
        if lo is not None and hi is not None and lo > hi:
            self.valid = False
            msg = f"price_band_low ({lo}) > price_band_high ({hi})"
            if msg not in self.validation_errors:
                self.validation_errors.append(msg)
        return self

    # -- lenient constructor ------------------------------------------------

    @classmethod
    def build(cls, **data: Any) -> "IpoRecord":
        """Construct a record without ever raising on bad field data.

        Attempts normal (validated) construction first. On any
        ``ValidationError`` (or other exception), falls back to
        ``model_construct`` — which bypasses validation — and records the
        failure in ``validation_errors`` with ``valid=False``. This guarantees
        no scraped data is discarded; bad records flow downstream flagged for
        inspection.
        """
        try:
            return cls(**data)
        except Exception as exc:  # noqa: BLE001 - intentional catch-all
            errors = data.get("validation_errors") or []
            if not isinstance(errors, list):
                errors = [str(errors)]
            errors = list(errors) + [f"construction error: {exc!r}"]
            data = {**data, "valid": False, "validation_errors": errors}
            # model_construct skips validation entirely; defaults are applied
            # for missing fields so the object is still well-formed.
            return cls.model_construct(**data)
