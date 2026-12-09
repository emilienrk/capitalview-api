"""Crypto accounts and transactions CRUD routes."""

import base64
import json
from typing import Annotated

from datetime import date, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlmodel import Session, select

from database import get_session
from dtos._extracted import describe_rejection
from models import User, CryptoAccount, CryptoTransaction
from services.auth import get_current_user, get_master_key
from services.community import refresh_community_positions
from models.enums import CryptoCompositeTransactionType, CryptoTransactionType, AssetType
from dtos import (
    CryptoAccountCreate,
    CryptoAccountUpdate,
    CryptoAccountBasicResponse,
    CryptoBulkImportRequest,
    CryptoBulkImportResponse,
    CryptoBulkCompositeImportRequest,
    CryptoBulkCompositeImportResponse,
    CryptoCompositeTransactionCreate,
    CryptoCompositeTransactionResponse,
    CryptoTransactionCreate,
    CryptoTransactionUpdate,
    CryptoTransactionBasicResponse,
    AccountSummaryResponse,
    PortfolioAccountSummaryResponse,
    AccountHistorySnapshotResponse,
    TransactionResponse,
    AssetSearchResult,
    AssetInfoResponse,
    CrossAccountTransferCreate,
    BinanceImportPreviewRequest,
    BinanceImportPreviewResponse,
    BinanceImportConfirmRequest,
    BinanceImportConfirmResponse,
    ExtractedCryptoTransaction,
    CryptoPhotoExtractResponse,
)
from services.ai.agents.extract_tx_agent import ExtractTxAgent
from services.imports.binance import generate_preview, execute_import
from services.crypto_account import (
    create_crypto_account,
    get_crypto_account,
    get_or_create_default_account,
    get_user_crypto_accounts,
    update_crypto_account,
    delete_crypto_account,
    get_crypto_account_history,
    get_all_crypto_accounts_history,
)
from services.settings import get_or_create_settings
from services.encryption import decrypt_data, hash_index
from services.transaction_origin import ORIGIN_MANUAL
from services.account_history import rebuild_after_opening_change, trigger_post_transaction_updates
from services.market import search_assets, get_assets_bulk_info, get_crypto_price
from services.crypto_transaction import (
    create_composite_crypto_transaction,
    create_cross_account_transfer,
    create_crypto_transaction,
    get_asset_key_balance,
    get_crypto_transaction,
    get_account_transactions,
    update_crypto_transaction,
    delete_crypto_transaction,
    get_crypto_account_summary,
    compute_balance_warning,
    ImmutableLegError,
    _account_owned_by_user as _crypto_account_owned_by_user,
)
from dtos.crypto import FIAT_ASSET_KEYS

router = APIRouter(prefix="/crypto", tags=["Crypto"])


class CryptoHistoricalPriceResponse(BaseModel):
    symbol: str
    as_of: date
    price: Decimal | None
    message: str | None = None


# ============== ACCOUNTS ==============

@router.post("/accounts", response_model=CryptoAccountBasicResponse, status_code=201)
def create_account(
    data: CryptoAccountCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Create a new crypto account/wallet."""
    settings = get_or_create_settings(session, current_user.uuid, master_key)
    if settings.crypto_module_enabled and settings.crypto_mode == "SINGLE":
        # In SINGLE mode only one account is allowed
        user_bidx = hash_index(current_user.uuid, master_key)
        existing = session.exec(
            select(CryptoAccount).where(CryptoAccount.user_uuid_bidx == user_bidx)
        ).first()
        if existing:
            raise HTTPException(
                status_code=403,
                detail="En mode portefeuille unique, un seul compte est autorisé.",
            )
    return create_crypto_account(session, data, current_user.uuid, master_key)


@router.get("/accounts", response_model=list[CryptoAccountBasicResponse])
def list_accounts(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """List all crypto accounts for current user."""
    return get_user_crypto_accounts(session, current_user.uuid, master_key)


@router.get("/accounts/default", response_model=PortfolioAccountSummaryResponse)
def get_default_account(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """
    Get (or transparently create) the single default account for SINGLE-mode users.
    Returns the full account summary with positions and calculated values.
    """
    account_model = get_or_create_default_account(session, current_user.uuid, master_key)

    transactions = get_account_transactions(session, account_model.uuid, master_key)
    summary = get_crypto_account_summary(session, transactions)

    # Decrypt account name
    account_name = decrypt_data(account_model.name_enc, master_key)

    # Create PortfolioAccountSummaryResponse with account metadata
    return PortfolioAccountSummaryResponse(
        account_id=account_model.uuid,
        account_name=account_name,
        account_type="CRYPTO",
        **summary.model_dump()
    )


@router.get("/history", response_model=list[AccountHistorySnapshotResponse])
def get_all_history(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
    include_current: bool = True,
):
    """Get aggregated historical snapshots across all crypto accounts."""
    return get_all_crypto_accounts_history(session, current_user.uuid, master_key, include_current)


@router.get("/accounts/{account_id}", response_model=AccountSummaryResponse)
def get_account(
    account_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
    db_only: bool = False,
):
    """Get a crypto account with positions and calculated values."""
    account_basic = get_crypto_account(session, account_id, current_user.uuid, master_key)
    if not account_basic:
        raise HTTPException(status_code=404, detail="Account not found")

    account_model = session.get(CryptoAccount, account_id)

    transactions = get_account_transactions(session, account_model.uuid, master_key)
    summary = get_crypto_account_summary(session, transactions, db_only=db_only)
    return summary


@router.get("/accounts/{account_id}/history", response_model=list[AccountHistorySnapshotResponse])
def get_account_history_route(
    account_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
    include_current: bool = True,
):
    """Get historical daily snapshots for a crypto account."""
    if not get_crypto_account(session, account_id, current_user.uuid, master_key):
        raise HTTPException(status_code=404, detail="Account not found")
    return get_crypto_account_history(session, account_id, master_key, include_current)


@router.put("/accounts/{account_id}", response_model=CryptoAccountBasicResponse)
def update_account(
    account_id: str,
    data: CryptoAccountUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Update a crypto account."""
    existing = get_crypto_account(session, account_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Account not found")

    account_model = session.get(CryptoAccount, account_id)
    previous_opened_at = account_model.opened_at
    result = update_crypto_account(session, account_model, data, master_key)
    rebuild_after_opening_change(
        current_user.uuid, account_id, master_key, previous_opened_at, account_model.opened_at
    )
    return result


@router.delete("/accounts/{account_id}", status_code=204)
def delete_account(
    account_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Delete a crypto account and all its transactions."""
    existing = get_crypto_account(session, account_id, current_user.uuid, master_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Account not found")

    delete_crypto_account(session, account_id, master_key)
    # What the community profile shows of the holdings it held goes with it.
    refresh_community_positions(session, current_user.uuid, master_key)
    return None


# ============== TRANSACTIONS ==============

@router.post("/transactions", response_model=CryptoTransactionBasicResponse, status_code=201)
def create_transaction(
    data: CryptoTransactionCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Create a single atomic crypto transaction."""
    account = get_crypto_account(session, data.account_id, current_user.uuid, master_key)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    resp = create_crypto_transaction(session, data, master_key, origin=ORIGIN_MANUAL)

    executed_date = data.executed_at.date() if hasattr(data.executed_at, "date") else data.executed_at
    trigger_post_transaction_updates(
        session=session,
        user_uuid=current_user.uuid,
        master_key=master_key,
        account_id=data.account_id,
        asset_type=AssetType.CRYPTO,
        affected_dates=[executed_date],
        affected_assets=[resp.asset_key],
    )

    return CryptoTransactionBasicResponse(
        id=resp.id,
        account_id=data.account_id,
        asset_key=resp.asset_key,
        type=data.type,
        amount=resp.amount,
        price_per_unit=resp.price_per_unit,
        executed_at=resp.executed_at,
        notes=data.notes,
        tx_hash=data.tx_hash,
    )


@router.post("/transactions/composite", response_model=CryptoCompositeTransactionResponse, status_code=201)
def create_composite_transaction(
    data: CryptoCompositeTransactionCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """
    Create 1-3 atomic transactions from a single user form submission.

    This endpoint accepts the composite DTO (primary asset + optional quote leg
    + optional crypto fee leg) and decomposes it server-side into atomic rows
    that all share the same group_uuid.

    Use this endpoint from the frontend "Add transaction" modal.
    Use POST /transactions for direct atomic inserts (CSV import, etc.).
    """
    account = get_crypto_account(session, data.account_id, current_user.uuid, master_key)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    info: str | None = None
    composite_type = CryptoCompositeTransactionType.normalize(data.type)
    if composite_type == CryptoCompositeTransactionType.FIAT_DEPOSIT:
        eur_balance_before = get_asset_key_balance(session, data.account_id, "EUR", master_key)
        if eur_balance_before < 0:
            negative_eur = abs(eur_balance_before).quantize(Decimal("0.01"))
            info = (
                "Info: votre solde EUR était négatif avant ce dépôt "
                f"({negative_eur} EUR)."
            )

    created = create_composite_crypto_transaction(session, data, master_key, origin=ORIGIN_MANUAL)

    rows = [
        CryptoTransactionBasicResponse(
            id=tx.id,
            account_id=data.account_id,
            group_uuid=tx.group_uuid,
            asset_key=tx.asset_key,
            type=CryptoTransactionType(tx.type),
            amount=tx.amount,
            price_per_unit=tx.price_per_unit,
            executed_at=tx.executed_at,
            notes=tx.notes if hasattr(tx, "notes") else None,
            tx_hash=None,
        )
        for tx in created
    ]

    warning = compute_balance_warning(session, data.account_id, created, master_key)

    executed_date = data.executed_at.date() if hasattr(data.executed_at, "date") else data.executed_at
    trigger_post_transaction_updates(
        session=session,
        user_uuid=current_user.uuid,
        master_key=master_key,
        account_id=data.account_id,
        asset_type=AssetType.CRYPTO,
        affected_dates=[executed_date],
        affected_assets=[tx.asset_key for tx in created],
    )

    return CryptoCompositeTransactionResponse(rows=rows, warning=warning, info=info)


@router.post("/transactions/cross-account-transfer", response_model=CryptoCompositeTransactionResponse, status_code=201)
def create_cross_account_transfer_route(
    data: CrossAccountTransferCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """
    Transfer crypto between two accounts owned by the same user.
    Creates a TRANSFER row in the source and a BUY (price=0) row in the
    destination, plus an optional FEE row in the source.
    """
    try:
        created = create_cross_account_transfer(session, data, current_user.uuid, master_key, origin=ORIGIN_MANUAL)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    rows = [
        CryptoTransactionBasicResponse(
            id=tx.id,
            account_id=data.from_account_id,
            group_uuid=tx.group_uuid,
            asset_key=tx.asset_key,
            type=CryptoTransactionType(tx.type),
            amount=tx.amount,
            price_per_unit=tx.price_per_unit,
            executed_at=tx.executed_at,
            notes=None,
            tx_hash=data.tx_hash,
        )
        for tx in created
    ]

    # For cross-account transfers the asset key is always debited from the source account
    warning = compute_balance_warning(
        session,
        data.from_account_id,
        created,
        master_key,
        extra_account_for_asset_keys={data.asset_key.upper(): data.from_account_id},
    )

    executed_date = data.executed_at.date() if hasattr(data.executed_at, "date") else data.executed_at
    transfer_assets = [data.asset_key] if data.asset_key not in FIAT_ASSET_KEYS else []

    # Update for source account
    trigger_post_transaction_updates(
        session=session,
        user_uuid=current_user.uuid,
        master_key=master_key,
        account_id=data.from_account_id,
        asset_type=AssetType.CRYPTO,
        affected_dates=[executed_date],
        affected_assets=transfer_assets,
    )

    # Update for destination account (community positions and dates are handled idempotently if called sequentially, but to be clean we should probably only call it once for community positions, but that's fine)
    trigger_post_transaction_updates(
        session=session,
        user_uuid=current_user.uuid,
        master_key=master_key,
        account_id=data.to_account_id,
        asset_type=AssetType.CRYPTO,
        affected_dates=[executed_date],
        affected_assets=transfer_assets,
    )

    return CryptoCompositeTransactionResponse(rows=rows, warning=warning)


@router.get("/transactions", response_model=list[TransactionResponse])
def list_transactions(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """List all crypto transactions for current user (history)."""
    accounts = get_user_crypto_accounts(session, current_user.uuid, master_key)

    all_transactions = []
    for acc in accounts:
        txs = get_account_transactions(session, acc.id, master_key)
        all_transactions.extend(txs)

    all_transactions.sort(key=lambda x: x.executed_at, reverse=True)

    return all_transactions


@router.post("/transactions/extract", response_model=CryptoPhotoExtractResponse)
async def extract_crypto_transactions_from_photo(
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
    file: UploadFile = File(...),
):
    content = await file.read()
    image_data = base64.b64encode(content).decode()
    media_type = file.content_type or "image/jpeg"

    agent = ExtractTxAgent(current_user.uuid, session, master_key)
    raw_json = await agent.analyse(image_data, media_type, AssetType.CRYPTO)

    try:
        parsed = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"L'agent n'a pas pu extraire de transactions valides : {exc}",
        )

    transactions = []
    if isinstance(parsed, list):
        tx_list = parsed
    elif isinstance(parsed, dict):
        tx_list = parsed.get("transactions", [])
    else:
        tx_list = []

    rejected: list[str] = []
    for tx in tx_list:
        if not isinstance(tx, dict):
            continue
        try:
            transactions.append(ExtractedCryptoTransaction(**tx))
        except Exception as exc:
            print(f"WARNING: Failed to parse crypto transaction: {tx}. Error: {exc}")
            rejected.append(describe_rejection(exc))

    if rejected and not transactions:
        # The model did read transactions: an empty list would tell the user
        # the photo was unreadable.
        raise HTTPException(
            status_code=422,
            detail=(
                f"{len(rejected)} transaction(s) lue(s) sur la photo, mais aucune n'a un "
                f"format exploitable ({rejected[0]}). Réessayez ou changez de modèle."
            ),
        )

    return CryptoPhotoExtractResponse(transactions=transactions)


@router.get("/transactions/{transaction_id}", response_model=TransactionResponse)
def get_transaction(
    transaction_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Get a specific crypto transaction."""
    transaction = get_crypto_transaction(session, transaction_id, current_user.uuid, master_key)
    if not transaction:
        raise HTTPException(status_code=404, detail="Transaction not found")

    return transaction


def _group_rows(session: Session, tx_model: CryptoTransaction) -> list[CryptoTransaction]:
    """The row and every other leg of its operation, whatever account holds them."""
    if not tx_model.group_uuid:
        return [tx_model]
    return list(session.exec(
        select(CryptoTransaction).where(CryptoTransaction.group_uuid == tx_model.group_uuid)
    ).all())


def _history_scope(
    rows: list[CryptoTransaction], master_key: str
) -> dict[str, tuple[list[date], set[str]]]:
    """Dates and crypto assets each account's history must be rebuilt from.

    A transfer between two accounts is one group: both histories hold it.
    """
    scope: dict[str, tuple[list[date], set[str]]] = {}
    for row in rows:
        dates, assets = scope.setdefault(row.account_id_bidx, ([], set()))
        try:
            dates.append(datetime.fromisoformat(
                decrypt_data(row.executed_at_enc, master_key).replace("Z", "+00:00")
            ).date())
        except Exception:
            dates.append(row.created_at.date())
        try:
            asset_key = decrypt_data(row.asset_key_enc, master_key)
            if asset_key not in FIAT_ASSET_KEYS:
                assets.add(asset_key)
        except Exception:
            pass
    return scope


def _rebuild_histories(
    session: Session,
    user_uuid: str,
    master_key: str,
    scope: dict[str, tuple[list[date], set[str]]],
) -> None:
    for account_id_bidx, (dates, assets) in scope.items():
        trigger_post_transaction_updates(
            session=session,
            user_uuid=user_uuid,
            master_key=master_key,
            account_id_bidx=account_id_bidx,
            asset_type=AssetType.CRYPTO,
            affected_dates=list(dict.fromkeys(dates)),
            affected_assets=sorted(assets),
        )


@router.put("/transactions/{transaction_id}", response_model=CryptoTransactionBasicResponse)
def update_transaction(
    transaction_id: str,
    data: CryptoTransactionUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Update a crypto transaction: its date (and its group's), notes, hash, or an ANCHOR's value."""
    tx_model = session.get(CryptoTransaction, transaction_id)
    if not tx_model:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if not _crypto_account_owned_by_user(session, tx_model.account_id_bidx, current_user.uuid, master_key):
        raise HTTPException(status_code=404, detail="Transaction not found")

    # Captured before the update so the rebuild starts from the earliest affected date.
    scope = _history_scope(_group_rows(session, tx_model), master_key)

    try:
        resp = update_crypto_transaction(session, tx_model, data, current_user.uuid, master_key)
    except ImmutableLegError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if resp is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    if data.executed_at:
        for dates, _ in scope.values():
            dates.append(data.executed_at.date())
    _rebuild_histories(session, current_user.uuid, master_key, scope)

    return CryptoTransactionBasicResponse(
        id=resp.id,
        account_id="unknown",  # account_id not stored on tx; caller knows it
        asset_key=resp.asset_key,
        type=CryptoTransactionType(resp.type),
        amount=resp.amount,
        price_per_unit=resp.price_per_unit,
        executed_at=resp.executed_at,
        notes=None,
        tx_hash=None,
    )


@router.delete("/transactions/{transaction_id}", status_code=204)
def delete_transaction(
    transaction_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Delete a crypto transaction and the rest of its group."""
    tx = get_crypto_transaction(session, transaction_id, current_user.uuid, master_key)
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")

    tx_model = session.get(CryptoTransaction, transaction_id)
    scope = _history_scope(_group_rows(session, tx_model), master_key)

    delete_crypto_transaction(session, transaction_id, current_user.uuid, master_key)
    _rebuild_histories(session, current_user.uuid, master_key, scope)

    return None


@router.get("/transactions/account/{account_id}", response_model=list[TransactionResponse])
def get_transactions_by_account(
    account_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Get all transactions for a specific account."""
    account = get_crypto_account(session, account_id, current_user.uuid, master_key)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    return get_account_transactions(session, account_id, master_key)


@router.post("/transactions/bulk", response_model=CryptoBulkImportResponse, status_code=201)
def bulk_import_transactions(
    data: CryptoBulkImportRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """Bulk import multiple crypto transactions."""
    account = get_crypto_account(session, data.account_id, current_user.uuid, master_key)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    created_responses = []

    for item in data.transactions:
        create_dto = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=item.asset_key,
            type=item.type,
            amount=item.amount,
            price_per_unit=item.price_per_unit,
            executed_at=item.executed_at,
            notes=item.notes,
            tx_hash=item.tx_hash,
        )

        resp = create_crypto_transaction(
            session, create_dto, master_key, group_uuid=item.group_uuid, origin=data.origin
        )

        basic = CryptoTransactionBasicResponse(
            id=resp.id,
            account_id=data.account_id,
            group_uuid=item.group_uuid,
            asset_key=resp.asset_key,
            type=item.type,
            amount=resp.amount,
            price_per_unit=resp.price_per_unit,
            executed_at=resp.executed_at,
            notes=item.notes,
            tx_hash=item.tx_hash,
        )
        created_responses.append(basic)

    past_dates = [
        item.executed_at.date() if hasattr(item.executed_at, "date") else item.executed_at
        for item in data.transactions
    ]

    trigger_post_transaction_updates(
        session=session,
        user_uuid=current_user.uuid,
        master_key=master_key,
        account_id=data.account_id,
        asset_type=AssetType.CRYPTO,
        affected_dates=past_dates,
        affected_assets=[
            item.asset_key
            for item in data.transactions
            if item.asset_key not in FIAT_ASSET_KEYS
        ]
    )

    return CryptoBulkImportResponse(
        imported_count=len(created_responses),
        transactions=created_responses
    )


@router.post("/transactions/bulk-composite", response_model=CryptoBulkCompositeImportResponse, status_code=201)
def bulk_composite_import_transactions(
    data: CryptoBulkCompositeImportRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session)
):
    """
    Bulk import composite operations from a CSV file.

    Each item in `transactions` represents one user-facing operation
    (e.g. "Buy 0.1 BTC for 3000 EUR + 0.01 BNB fee") and is decomposed
    server-side into 1-4 atomic rows sharing a group_uuid, exactly like
    POST /transactions/composite.
    """
    account = get_crypto_account(session, data.account_id, current_user.uuid, master_key)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    total_atomic_rows = 0

    for item in data.transactions:
        composite_dto = CryptoCompositeTransactionCreate(
            account_id=data.account_id,
            type=item.type,
            asset_key=item.asset_key,
            amount=item.amount,
            quote_asset_key=item.quote_asset_key,
            quote_amount=item.quote_amount,
            eur_amount=item.eur_amount,
            fee_included=item.fee_included,
            fee_asset_key=item.fee_asset_key,
            fee_amount=item.fee_amount,
            executed_at=item.executed_at,
            tx_hash=item.tx_hash,
            notes=item.notes,
        )
        created = create_composite_crypto_transaction(session, composite_dto, master_key, origin=data.origin)
        total_atomic_rows += len(created)

    past_dates = [
        item.executed_at.date() if hasattr(item.executed_at, "date") else item.executed_at
        for item in data.transactions
    ]

    trigger_post_transaction_updates(
        session=session,
        user_uuid=current_user.uuid,
        master_key=master_key,
        account_id=data.account_id,
        asset_type=AssetType.CRYPTO,
        affected_dates=past_dates,
        affected_assets=[
            item.asset_key
            for item in data.transactions
            if item.asset_key not in FIAT_ASSET_KEYS
        ]
    )

    return CryptoBulkCompositeImportResponse(
        imported_count=total_atomic_rows,
        groups_count=len(data.transactions),
    )


@router.get("/market/search", response_model=list[AssetSearchResult])
def search_crypto_assets(
    q: str,
    current_user: Annotated[User, Depends(get_current_user)],
):
    """Search for crypto assets by name or symbol."""
    if not q:
        return []
    results = search_assets(q, AssetType.CRYPTO)

    return [
        AssetSearchResult(
            symbol=r["symbol"],
            name=r.get("name"),
            exchange=r.get("exchange"),
            type=r.get("type"),
            currency=r.get("currency")
        ) for r in results
    ]


@router.post("/market/info", response_model=list[AssetInfoResponse])
def get_crypto_assets_info(
    symbols: list[str],
    current_user: Annotated[User, Depends(get_current_user)],
    session: Session = Depends(get_session),
):
    """Get live data for multiple crypto assets."""
    if not symbols:
        return []

    data = get_assets_bulk_info(session, symbols, AssetType.CRYPTO)

    response = []
    for symbol, info in data.items():
        response.append(AssetInfoResponse(
            symbol=symbol,
            asset_key=symbol,
            name=info.get("name"),
            price=info.get("price"),
            currency=info.get("currency"),
            exchange=info.get("exchange"),
            type=None
        ))
    return response


# ============== BINANCE IMPORT ==============

@router.post("/import/binance/preview", response_model=BinanceImportPreviewResponse)
def preview_binance_import(
    data: BinanceImportPreviewRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Session = Depends(get_session),
):
    """
    Parse a Binance CSV and return a preview of grouped transactions.

    Groups sharing the same UTC second receive a common group.
    Groups that need a manual EUR anchor are flagged with
    ``needs_eur_input = true``.
    EUR amounts are pre-filled from historical market prices when available.
    """
    return generate_preview(data.csv_content, session=session)


@router.post("/import/binance/confirm", response_model=BinanceImportConfirmResponse, status_code=201)
def confirm_binance_import(
    data: BinanceImportConfirmRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    master_key: Annotated[str, Depends(get_master_key)],
    session: Session = Depends(get_session),
):
    """
    Create all transactions from a validated Binance import preview.

    The frontend sends back the preview groups (possibly with
    ``eur_amount`` filled in) and the target ``account_id``.
    """
    account = get_crypto_account(session, data.account_id, current_user.uuid, master_key)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")

    # Validate: every group that needs EUR must have eur_amount
    for g in data.groups:
        if g.needs_eur_input and (g.eur_amount is None or g.eur_amount < 0):
            raise HTTPException(
                status_code=422,
                detail=f"Le groupe #{g.group_index + 1} nécessite un montant EUR.",
            )

    result = execute_import(session, data.account_id, data.groups, master_key)

    # Extract affected dates and symbols
    past_dates = []
    affected_assets = set()
    for g in data.groups:
        try:
            executed_date = date.fromisoformat(g.timestamp[:10])
            past_dates.append(executed_date)
        except Exception:
            pass
        for row in g.rows:
            if row.mapped_asset_key and row.mapped_asset_key not in FIAT_ASSET_KEYS:
                affected_assets.add(row.mapped_asset_key)

    trigger_post_transaction_updates(
        session=session,
        user_uuid=current_user.uuid,
        master_key=master_key,
        account_id=data.account_id,
        asset_type=AssetType.CRYPTO,
        affected_dates=past_dates,
        affected_assets=list(affected_assets)
    )

    return result

@router.get("/market/price", response_model=CryptoHistoricalPriceResponse)
def get_crypto_historical_price(
    symbol: str,
    as_of: date,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Session = Depends(get_session),
):
    """Get historical or current price for a single crypto."""
    price = get_crypto_price(session, symbol, as_of=as_of)
    message = None
    if price is None:
        message = f"Aucun prix historique exact n'a été trouvé pour {symbol.upper()} au {as_of.isoformat()}."
    return CryptoHistoricalPriceResponse(symbol=symbol, as_of=as_of, price=price, message=message)
