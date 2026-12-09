from datetime import datetime
from decimal import Decimal

from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from dtos._extracted import ReadDatetimeInput, ReadDecimal, ReadDecimalOpt, ReadUpper

from dtos._dates import (
    UtcDatetimeOut,
    ValidDateOpt,
    ValidDateReq,
    ValidDatetime,
    ValidDatetimeOpt,
)


from models.enums import CryptoCompositeTransactionType, CryptoTransactionType
from models.currency import CURRENCY_CODES


class CryptoAccountCreate(BaseModel):
    name: str
    platform: str | None = None
    public_address: str | None = None
    opened_at: ValidDateOpt = None


class CryptoAccountUpdate(BaseModel):
    name: str | None = None
    platform: str | None = None
    public_address: str | None = None
    opened_at: ValidDateOpt = None


class CryptoAccountBasicResponse(BaseModel):
    id: str
    name: str
    platform: str | None = None
    public_address: str | None = None
    opened_at: ValidDateOpt = None
    created_at: datetime
    updated_at: datetime


class CryptoTransactionCreate(BaseModel):
    """
    Atomic operation. Composite actions share group_uuid.
    price_per_unit is always EUR. REWARD price=0. ANCHOR price=1.

    amount must be strictly positive, except for ANCHOR: it carries a EUR
    cost basis (not a quantity), which is legitimately 0 for an asset that
    cost nothing to acquire (e.g. a transferred staking reward).
    """
    account_id: str
    asset_key: str
    type: CryptoTransactionType
    amount: Decimal = Field(ge=0)
    price_per_unit: Decimal = Field(ge=0)
    executed_at: ValidDatetime
    tx_hash: str | None = None
    notes: str | None = None

    @model_validator(mode="after")
    def amount_positive_unless_anchor(self) -> "CryptoTransactionCreate":
        if self.type != CryptoTransactionType.ANCHOR and self.amount <= 0:
            raise ValueError("amount doit être strictement positif")
        return self


class CryptoTransactionUpdate(BaseModel):
    """What a stored row may still change. A row is one leg of a group: its asset,
    type, quantity or price change the whole operation, which is recreated
    instead (docs/crypto-ledger.md)."""
    # Only on an ANCHOR: the group's euro value, which no other leg repeats.
    amount: Decimal | None = Field(None, ge=0)
    # Only between DEPOSIT and GIFT on a euro leg: whose money it was.
    type: CryptoTransactionType | None = None
    executed_at: ValidDatetimeOpt = None
    tx_hash: str | None = None
    notes: str | None = None


class CryptoTransactionBulkCreate(BaseModel):
    asset_key: str
    type: CryptoTransactionType
    amount: Decimal = Field(gt=0)
    price_per_unit: Decimal = Field(ge=0)
    executed_at: ValidDatetime
    tx_hash: str | None = None
    notes: str | None = None
    group_uuid: str | None = None


class CryptoBulkImportRequest(BaseModel):
    account_id: str
    transactions: list[CryptoTransactionBulkCreate]
    # Where the rows come from (services/transaction_origin.py).
    origin: Literal["bulk", "photo"] = "bulk"


class CryptoBulkImportResponse(BaseModel):
    imported_count: int
    transactions: list["CryptoTransactionBasicResponse"]


class CryptoTransactionBasicResponse(BaseModel):
    id: str
    account_id: str
    group_uuid: str | None = None
    asset_key: str
    type: CryptoTransactionType
    amount: Decimal
    price_per_unit: Decimal
    executed_at: UtcDatetimeOut
    tx_hash: str | None = None
    notes: str | None = None


class CryptoCompositeTransactionResponse(BaseModel):
    """
    Wrapper returned by POST /transactions/composite and
    POST /transactions/cross-account-transfer.

    ``warning`` is set when one or more debited symbols end up with a
    negative balance after the operation (non-blocking — the transaction
    was still persisted).

    ``info`` is an optional informational message for UX hints
    (for example: existing negative EUR balance before a fiat deposit).
    """
    rows: list[CryptoTransactionBasicResponse]
    warning: str | None = None
    info: str | None = None


# Historical name, kept because ~50 call sites across crypto, community and the
# import paths read it. The codes themselves now live in models.currency, which
# is the single source the web app and the API route read too.
FIAT_ASSET_KEYS: frozenset[str] = CURRENCY_CODES


class CrossAccountTransferCreate(BaseModel):
    """
    Cross-account crypto transfer.
    Creates a TRANSFER outbound row in the source account and a BUY (price=0)
    inbound row in the destination account, linked by a shared group_uuid.
    Optional fee row (in crypto) is added to the source account.
    """
    from_account_id: str
    to_account_id: str
    asset_key: str
    amount: Decimal = Field(gt=0)
    fee_asset_key: str | None = None
    fee_amount: Decimal | None = Field(default=None, ge=0)
    executed_at: ValidDatetime
    tx_hash: str | None = None
    notes: str | None = None


class CryptoCompositeTransactionCreate(BaseModel):
    """
    Composite transaction DTO — decomposed server-side into atomic rows.

    EUR anchor
    ----------
    The user provides `eur_amount` = total trade value in EUR.
    All atomic EUR prices are computed by the service:
      - Crypto rows (BUY, SPEND, FEE): price_per_unit = 0 in DB.
    - Fiat rows (ANCHOR, DEPOSIT, WITHDRAW): price_per_unit ≥ 1.
      - ANCHOR.amount = eur_amount (+ fee if not included).

    Fee model (fee_included)
    ------------------------
    • True: fee is informational. FEE row price = 0.
    • False: fee inflates total cost. ANCHOR carries base + fee.
    """
    account_id: str
    type: CryptoCompositeTransactionType
    asset_key: str
    amount: Decimal = Field(gt=0)

    quote_asset_key: str | None = None
    quote_amount: Decimal | None = Field(default=None, ge=0)

    eur_amount: Decimal | None = Field(default=None, ge=0)

    fee_included: bool = True
    fee_percentage: Decimal | None = Field(default=None, ge=0)
    fee_eur: Decimal | None = Field(default=None, ge=0)
    fee_asset_key: str | None = None
    fee_amount: Decimal | None = Field(default=None, ge=0)

    executed_at: ValidDatetime
    tx_hash: str | None = None
    notes: str | None = None


# ── Bulk Composite Import DTOs ───────────────────────────────

class CryptoCompositeBulkItem(BaseModel):
    """
    One composite operation for bulk CSV import.
    account_id is injected server-side from the request envelope.
    """
    type: CryptoCompositeTransactionType
    asset_key: str
    amount: Decimal = Field(gt=0)
    quote_asset_key: str | None = None
    quote_amount: Decimal | None = Field(default=None, ge=0)
    eur_amount: Decimal | None = Field(default=None, ge=0)
    fee_included: bool = True
    fee_asset_key: str | None = None
    fee_amount: Decimal | None = Field(default=None, ge=0)
    executed_at: ValidDatetime
    tx_hash: str | None = None
    notes: str | None = None


class CryptoBulkCompositeImportRequest(BaseModel):
    """Bulk import of composite operations from a CSV file."""
    account_id: str
    transactions: list[CryptoCompositeBulkItem]
    # Where the rows come from (services/transaction_origin.py).
    origin: Literal["bulk", "photo"] = "bulk"


class CryptoBulkCompositeImportResponse(BaseModel):
    imported_count: int   # total atomic rows created
    groups_count: int     # number of composite operations processed


# ── Binance Import DTOs ──────────────────────────────────────

class BinanceImportRowPreview(BaseModel):
    """One CSV row mapped to an atomic transaction."""
    operation: str
    coin: str
    change: float
    mapped_type: str
    mapped_asset_key: str
    mapped_amount: float
    mapped_price: float


class BinanceImportGroupPreview(BaseModel):
    """One group (same timestamp) of CSV rows."""
    group_index: int
    timestamp: str
    rows: list[BinanceImportRowPreview]
    summary: str
    has_eur: bool
    auto_eur_amount: float | None = None
    needs_eur_input: bool
    hint_usdc_amount: float | None = None
    eur_amount: float | None = None
    is_duplicate: bool = False


class BinanceImportPreviewRequest(BaseModel):
    csv_content: str


class BinanceImportPreviewResponse(BaseModel):
    total_groups: int
    total_rows: int
    groups_needing_eur: int
    groups: list[BinanceImportGroupPreview]


class BinanceImportConfirmRequest(BaseModel):
    account_id: str
    groups: list[BinanceImportGroupPreview]


class BinanceImportConfirmResponse(BaseModel):
    imported_count: int
    groups_count: int


class ExtractedCryptoTransaction(BaseModel):
    type: Annotated[CryptoCompositeTransactionType, ReadUpper]
    asset_key: str
    amount: ReadDecimal = Field(gt=0)
    quote_asset_key: str | None = None
    quote_amount: ReadDecimalOpt = Field(default=None, ge=0)
    fee_asset_key: str | None = None
    fee_amount: ReadDecimalOpt = Field(default=None, ge=0)
    executed_at: Annotated[ValidDatetime, ReadDatetimeInput]
    tx_hash: str | None = None
    notes: str | None = None


class CryptoPhotoExtractResponse(BaseModel):
    transactions: list[ExtractedCryptoTransaction]