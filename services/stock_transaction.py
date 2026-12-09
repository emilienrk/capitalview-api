"""Stock transaction services."""

from decimal import Decimal
from datetime import datetime, date, timezone

from sqlmodel import Session, select

from models import StockAccount, StockTransaction
from models.market import MarketAsset
from models.enums import AssetType, StockTransactionType
from dtos import (
    StockTransactionCreate,
    StockTransactionUpdate,
    TransactionResponse,
    PositionResponse,
    AccountSummaryResponse,
    OrderFeesResponse,
)
from services.encryption import encrypt_data, decrypt_data, hash_index
from services.market import get_stock_info, get_or_create_market_asset
from services.analytics.fees import analyse_fees
from services.stock_provisions import (
    ProvisionChange,
    ProvisionIsDerived,
    cash_effect,
    is_provision,
    reconcile_provisions,
)
from services.transaction_origin import encrypt_origin, read_origin


def bulk_tx_order_key(item_with_index: tuple[int, object]) -> tuple:
    """Deterministic processing order for bulk stock imports.

    We replay transactions chronologically so SELL validation sees prior BUY rows.
    For identical timestamps, we process cash/funding first, then inventory changes.
    """
    index, item = item_with_index
    type_priority = {
        "DEPOSIT": 0,
        "GIFT": 0,
        "DIVIDEND": 1,
        "BUY": 2,
        "SELL": 3,
    }
    raw_executed_at = getattr(item, "executed_at", None)
    if isinstance(raw_executed_at, datetime):
        executed_at = (
            raw_executed_at.replace(tzinfo=timezone.utc)
            if raw_executed_at.tzinfo is None
            else raw_executed_at.astimezone(timezone.utc)
        ).isoformat()
        date_rank = 0
    else:
        executed_at = ""
        date_rank = 1

    item_type = item.type.value if hasattr(item.type, "value") else str(item.type)
    return (date_rank, executed_at, type_priority.get(item_type, 99), index)


def bulk_create_stock_transactions(
    session: Session,
    account_id: str,
    items: list,
    master_key: str,
    origin: str | None = None,
) -> tuple[list[TransactionResponse], list[ProvisionChange]]:
    """
    Create many stock transactions in replay order (shared by the bulk route
    and the CSV import parsers), then the account's provisions once: returns
    the rows created and the provisions changed.

    ``items`` are objects with asset_key, type, amount, price_per_unit, fees,
    executed_at, notes. Rows failing business validation (e.g. SELL without
    inventory) are silently skipped, like the bulk route.
    """
    created: list[TransactionResponse] = []
    ordered = [item for _, item in sorted(enumerate(items), key=bulk_tx_order_key)]

    for item in ordered:
        item_type = item.type.value if hasattr(item.type, "value") else str(item.type)
        try:
            if item_type == "DEPOSIT":
                resp = create_eur_deposit(
                    session=session,
                    account_uuid=account_id,
                    amount=item.amount,
                    executed_at=item.executed_at,
                    master_key=master_key,
                    notes=item.notes,
                    fees=item.fees,
                    origin=origin,
                    reconcile=False,
                )
            else:
                create_dto = StockTransactionCreate(
                    account_id=account_id,
                    asset_key=item.asset_key,
                    type=item.type,
                    amount=item.amount,
                    price_per_unit=item.price_per_unit,
                    fees=item.fees,
                    executed_at=item.executed_at,
                    notes=item.notes,
                )
                resp = create_stock_transaction(session, create_dto, master_key, origin=origin, reconcile=False)
            created.append(resp)
        except ValueError:
            continue

    return created, reconcile_provisions(session, hash_index(account_id, master_key), master_key)


def _decrypt_transaction(tx: StockTransaction, master_key: str) -> TransactionResponse:
    """Decrypt a StockTransaction and return a response with calculated totals."""
    asset_key = decrypt_data(tx.asset_key_enc, master_key)
    type_str = decrypt_data(tx.type_enc, master_key)
    amount = Decimal(decrypt_data(tx.amount_enc, master_key))
    price = Decimal(decrypt_data(tx.price_per_unit_enc, master_key))
    fees = Decimal(decrypt_data(tx.fees_enc, master_key))
    exec_at_str = decrypt_data(tx.executed_at_enc, master_key)
    try:
        dt = datetime.fromisoformat(exec_at_str.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        executed_at = dt
    except ValueError:
        dt = tx.created_at
        if dt and dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        executed_at = dt

    notes = decrypt_data(tx.notes_enc, master_key) if tx.notes_enc else None

    if type_str in ("DEPOSIT", "GIFT") and asset_key == "EUR":
        total_cost = amount - fees
        fees_pct = (fees / amount * 100) if amount > 0 else Decimal("0")
    else:
        total_cost = (amount * price) + fees
        fees_pct = (fees / total_cost * 100) if total_cost > 0 else Decimal("0")

    return TransactionResponse(
        id=tx.uuid,
        asset_key=asset_key,
        type=type_str,
        amount=amount,
        price_per_unit=price,
        fees=fees,
        executed_at=executed_at,
        notes=notes,
        total_cost=total_cost,
        fees_percentage=round(fees_pct, 2),
        origin=read_origin(tx, master_key),
    )


def create_eur_deposit(
    session: Session,
    account_uuid: str,
    amount: Decimal,
    executed_at: datetime,
    master_key: str,
    notes: str | None = None,
    fees: Decimal = Decimal("0"),
    auto_provision: bool = False,
    origin: str | None = None,
    reconcile: bool = True,
) -> TransactionResponse:
    """Record a EUR cash deposit into a stock account.

    Uses type=DEPOSIT + asset_key=EUR as sentinel: price_per_unit=1 (EUR is source of
    truth, no market call needed).

    `auto_provision` marks a deposit the app wrote itself rather than one the
    user declared: it never stands for a transfer from the bank. A real one
    takes over the provisions it covers (`reconcile`, docs/stock-ledger.md P3).
    """
    account_bidx = hash_index(account_uuid, master_key)

    transaction = StockTransaction(
        account_id_bidx=account_bidx,
        asset_key_enc=encrypt_data("EUR", master_key),
        type_enc=encrypt_data("DEPOSIT", master_key),
        amount_enc=encrypt_data(str(amount), master_key),
        price_per_unit_enc=encrypt_data("1", master_key),
        fees_enc=encrypt_data(str(fees), master_key),
        executed_at_enc=encrypt_data(executed_at.isoformat(), master_key),
        notes_enc=encrypt_data(notes, master_key) if notes else None,
        is_auto_provision=auto_provision,
        origin_enc=encrypt_origin(origin, master_key),
    )
    session.add(transaction)
    session.commit()
    session.refresh(transaction)
    if reconcile and not auto_provision:
        reconcile_provisions(session, account_bidx, master_key)

    return TransactionResponse(
        id=transaction.uuid,
        asset_key="EUR",
        type="DEPOSIT",
        amount=amount,
        price_per_unit=Decimal("1"),
        fees=fees,
        executed_at=executed_at,
        total_cost=amount - fees,
        fees_percentage=round((fees / amount * 100), 2) if amount > 0 else Decimal("0"),
        origin=origin,
    )


def _compute_eur_balance(
    session: Session,
    account_uuid: str,
    master_key: str,
    as_of: datetime | None = None,
) -> Decimal:
    txs = get_account_transactions(session, account_uuid, master_key)
    if as_of is not None:
        if hasattr(as_of, "tzinfo") and as_of.tzinfo is not None:
            as_of = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        txs = [tx for tx in txs if tx.executed_at <= as_of]
    return sum((cash_effect(tx) for tx in txs), Decimal("0"))


def _compute_held_quantity(
    session: Session, account_uuid: str, asset_key: str, master_key: str,
    as_of: datetime | None = None,
) -> Decimal:
    """Return the net quantity held for a given ISIN, optionally as of a given moment."""
    txs = get_account_transactions(session, account_uuid, master_key)
    if as_of is not None:
        if hasattr(as_of, "tzinfo") and as_of.tzinfo is not None:
            as_of = as_of.astimezone(timezone.utc).replace(tzinfo=None)
        txs = [tx for tx in txs if tx.executed_at <= as_of]
    held = Decimal("0")
    for tx in txs:
        if tx.asset_key != asset_key:
            continue
        if tx.type == "BUY":
            held += tx.amount
        elif tx.type == "SELL":
            held -= tx.amount
    return held


def _compute_held_quantity_by_bidx(
    session: Session, account_id_bidx: str, asset_key: str, master_key: str,
    exclude_tx_uuid: str | None = None,
    as_of: datetime | None = None,
) -> Decimal:
    """Same as _compute_held_quantity but works directly from the stored bidx.

    Used in update_stock_transaction where we have the bidx but not the UUID.
    exclude_tx_uuid allows discounting the current transaction being edited.
    as_of restricts the replay to transactions executed on or before it.
    """
    if as_of is not None and hasattr(as_of, "tzinfo") and as_of.tzinfo is not None:
        as_of = as_of.astimezone(timezone.utc).replace(tzinfo=None)

    raw_txs = session.exec(
        select(StockTransaction).where(StockTransaction.account_id_bidx == account_id_bidx)
    ).all()
    held = Decimal("0")
    for raw in raw_txs:
        if exclude_tx_uuid and raw.uuid == exclude_tx_uuid:
            continue
        tx_type = decrypt_data(raw.type_enc, master_key)
        tx_asset_key = decrypt_data(raw.asset_key_enc, master_key)
        if tx_asset_key != asset_key:
            continue
        if as_of is not None:
            exec_at_str = decrypt_data(raw.executed_at_enc, master_key)
            tx_executed_at = datetime.fromisoformat(exec_at_str.replace("Z", "+00:00"))
            if tx_executed_at.tzinfo is not None:
                tx_executed_at = tx_executed_at.astimezone(timezone.utc).replace(tzinfo=None)
            if tx_executed_at > as_of:
                continue
        tx_amount = Decimal(decrypt_data(raw.amount_enc, master_key))
        if tx_type == "BUY":
            held += tx_amount
        elif tx_type == "SELL":
            held -= tx_amount
    return held


def create_stock_transaction(
    session: Session,
    data: StockTransactionCreate,
    master_key: str,
    origin: str | None = None,
    reconcile: bool = True,
) -> TransactionResponse:
    """Create a new encrypted stock transaction.

    A BUY the account lacks cash for is provisioned by `reconcile_provisions`
    (docs/stock-ledger.md P2), once the row is stored.
    """
    if data.asset_key:
        data.asset_key = data.asset_key.strip()

    if data.type == StockTransactionType.GIFT:
        data.asset_key, data.price_per_unit = "EUR", Decimal("1")

    # Validate SELL quantity against current position
    if data.type.value == "SELL" and data.asset_key != "EUR":
        held = _compute_held_quantity(session, data.account_id, data.asset_key, master_key, as_of=data.executed_at)
        if data.amount > held:
            raise ValueError(
                f"Quantité vendue ({data.amount}) supérieure à la position détenue ({round(held, 8)})"
            )

    account_bidx = hash_index(data.account_id, master_key)
    asset_key_enc = encrypt_data(data.asset_key, master_key)
    type_enc = encrypt_data(data.type.value, master_key)
    amount_enc = encrypt_data(str(data.amount), master_key)
    price_enc = encrypt_data(str(data.price_per_unit), master_key)
    fees_enc = encrypt_data(str(data.fees), master_key)
    exec_at_enc = encrypt_data(data.executed_at.isoformat(), master_key)

    # EUR is the cash sentinel, not a listed asset: a market search for it
    # returns the EUR/USD rate and would register that as a stock.
    if data.asset_key != "EUR":
        mp = get_or_create_market_asset(session, data.asset_key, AssetType.STOCK)
        if not mp:
            raise ValueError(f"ISIN inconnu ou introuvable : {data.asset_key}")

    notes_enc = None
    if data.notes:
        notes_enc = encrypt_data(data.notes, master_key)

    transaction = StockTransaction(
        account_id_bidx=account_bidx,
        asset_key_enc=asset_key_enc,
        type_enc=type_enc,
        amount_enc=amount_enc,
        price_per_unit_enc=price_enc,
        fees_enc=fees_enc,
        executed_at_enc=exec_at_enc,
        notes_enc=notes_enc,
        origin_enc=encrypt_origin(origin, master_key),
    )

    session.add(transaction)
    session.commit()
    session.refresh(transaction)
    if reconcile:
        reconcile_provisions(session, account_bidx, master_key)
        session.refresh(transaction)

    return _decrypt_transaction(transaction, master_key)


def _account_owned_by_user(
    session: Session,
    account_id_bidx: str,
    user_uuid: str,
    master_key: str,
) -> bool:
    """Check that account_id_bidx belongs to one of the user's stock accounts."""
    user_bidx = hash_index(user_uuid, master_key)
    accounts = session.exec(
        select(StockAccount).where(StockAccount.user_uuid_bidx == user_bidx)
    ).all()
    return any(hash_index(acc.uuid, master_key) == account_id_bidx for acc in accounts)


def get_stock_transaction(
    session: Session,
    transaction_uuid: str,
    user_uuid: str,
    master_key: str,
) -> TransactionResponse | None:
    """Get a single transaction by UUID, if it belongs to the user."""
    transaction = session.get(StockTransaction, transaction_uuid)
    if not transaction:
        return None
    if not _account_owned_by_user(session, transaction.account_id_bidx, user_uuid, master_key):
        return None
    return _decrypt_transaction(transaction, master_key)


def update_stock_transaction(
    session: Session,
    transaction: StockTransaction,
    data: StockTransactionUpdate,
    user_uuid: str,
    master_key: str,
) -> TransactionResponse | None:
    """Update an existing stock transaction (only provided fields)."""
    if not _account_owned_by_user(session, transaction.account_id_bidx, user_uuid, master_key):
        return None

    if data.asset_key:
        data.asset_key = data.asset_key.strip()

    # Validate SELL quantity: compute held quantity excluding this transaction itself
    current = _decrypt_transaction(transaction, master_key)
    if is_provision(transaction, current):
        raise ProvisionIsDerived()
    effective_type = data.type.value if data.type is not None else current.type
    if effective_type == StockTransactionType.GIFT.value:
        data.asset_key, data.price_per_unit = "EUR", Decimal("1")
    effective_asset_key = data.asset_key if data.asset_key is not None else current.asset_key
    effective_amount = data.amount if data.amount is not None else current.amount

    effective_executed_at = data.executed_at if data.executed_at is not None else current.executed_at

    if effective_type == "SELL" and effective_asset_key and effective_asset_key != "EUR":
        # Compute held quantity without this transaction so we can re-validate cleanly
        held = _compute_held_quantity_by_bidx(
            session, transaction.account_id_bidx, effective_asset_key, master_key,
            exclude_tx_uuid=transaction.uuid,
            as_of=effective_executed_at,
        )
        if effective_amount > held:
            raise ValueError(
                f"Quantité vendue ({effective_amount}) supérieure à la position détenue ({round(held, 8)})"
            )

    if data.asset_key is not None:
        transaction.asset_key_enc = encrypt_data(data.asset_key, master_key) if data.asset_key else None
        
    if data.type is not None:
        transaction.type_enc = encrypt_data(data.type.value, master_key)
    if data.amount is not None:
        transaction.amount_enc = encrypt_data(str(data.amount), master_key)
    if data.price_per_unit is not None:
        transaction.price_per_unit_enc = encrypt_data(str(data.price_per_unit), master_key)
    if data.fees is not None:
        transaction.fees_enc = encrypt_data(str(data.fees), master_key)
    if data.executed_at is not None:
        transaction.executed_at_enc = encrypt_data(data.executed_at.isoformat(), master_key)
    if data.notes is not None:
        transaction.notes_enc = encrypt_data(data.notes, master_key)

    session.add(transaction)
    session.commit()
    reconcile_provisions(session, transaction.account_id_bidx, master_key)
    session.refresh(transaction)

    return _decrypt_transaction(transaction, master_key)


def overwrite_from_import(
    session: Session, account_id: str, transaction_uuid: str, item, master_key: str, origin: str
) -> bool:
    """Replace a stored row with the imported one that stands for it, in place
    (docs/stock-ledger.md D5): its id stays, the file's values and origin win.
    False when the row is gone or the file's SELL would exceed the position;
    the stored row is then left as it was. Provisions are left to the caller."""
    transaction = session.get(StockTransaction, transaction_uuid)
    if transaction is None or transaction.account_id_bidx != hash_index(account_id, master_key):
        return False
    item_type = item.type.value if hasattr(item.type, "value") else str(item.type)
    if item_type == "SELL" and item.asset_key != "EUR":
        held = _compute_held_quantity_by_bidx(
            session, transaction.account_id_bidx, item.asset_key, master_key,
            exclude_tx_uuid=transaction.uuid, as_of=item.executed_at,
        )
        if item.amount > held:
            return False
    transaction.amount_enc = encrypt_data(str(item.amount), master_key)
    transaction.price_per_unit_enc = encrypt_data(str(item.price_per_unit), master_key)
    transaction.fees_enc = encrypt_data(str(item.fees), master_key)
    transaction.executed_at_enc = encrypt_data(item.executed_at.isoformat(), master_key)
    if item.notes:
        transaction.notes_enc = encrypt_data(item.notes, master_key)
    transaction.origin_enc = encrypt_origin(origin, master_key)
    session.add(transaction)
    session.commit()
    return True


def delete_stock_transaction(
    session: Session,
    transaction_uuid: str,
    user_uuid: str,
    master_key: str,
) -> bool:
    """Delete a transaction by UUID, if it belongs to the user."""
    transaction = session.get(StockTransaction, transaction_uuid)
    if not transaction:
        return False
    if not _account_owned_by_user(session, transaction.account_id_bidx, user_uuid, master_key):
        return False
    if is_provision(transaction, _decrypt_transaction(transaction, master_key)):
        raise ProvisionIsDerived()

    account_bidx = transaction.account_id_bidx
    session.delete(transaction)
    session.commit()
    reconcile_provisions(session, account_bidx, master_key)
    return True


def get_account_transactions(
    session: Session,
    account_uuid: str,
    master_key: str,
) -> list[TransactionResponse]:
    """Get all transactions for a specific account with enriched market data."""
    account_bidx = hash_index(account_uuid, master_key)

    transactions = session.exec(
        select(StockTransaction).where(StockTransaction.account_id_bidx == account_bidx)
    ).all()

    decoded = [_decrypt_transaction(tx, master_key) for tx in transactions]
    decoded.sort(key=lambda tx: tx.executed_at, reverse=True)

    asset_keys = {tx.asset_key for tx in decoded if tx.asset_key != "EUR"}
    if asset_keys:
        assets = session.exec(select(MarketAsset).where(MarketAsset.asset_key.in_(asset_keys))).all()
        by_key = {asset.asset_key: asset for asset in assets}
        for tx in decoded:
            asset = by_key.get(tx.asset_key)
            if asset:
                tx.name = asset.name
                tx.symbol = asset.symbol
    return decoded


def summarise_order_fees(transactions: list[TransactionResponse]) -> OrderFeesResponse:
    """Brokerage on an account's orders, extrapolated as Analyse › Frais does.

    The estimate covers buy fees only, the ones the fee model is read from; sell
    fees are added as keyed in.
    """
    sell_fees = sum(
        (tx.fees for tx in transactions if tx.type == "SELL" and tx.asset_key != "EUR"),
        Decimal("0"),
    )
    analysis = analyse_fees(transactions, None)
    if analysis is None:
        return OrderFeesResponse(recorded=round(sell_fees, 2))
    return OrderFeesResponse(
        recorded=round(analysis.recorded_fees + sell_fees, 2),
        estimated=round(analysis.total_fees + sell_fees, 2) if analysis.is_estimated else None,
        buy_orders=analysis.order_count,
        buy_orders_with_fee=analysis.orders_with_fee,
    )

def get_stock_account_summary(
    session: Session,
    transactions: list[TransactionResponse],
    as_of: date = None,
    db_only: bool = False,
    preloaded_prices: dict[str, Decimal] = None,
) -> AccountSummaryResponse:
    if as_of is None:
        as_of = date.today()

    transactions.sort(key=lambda x: x.executed_at)
    transactions = [tx for tx in transactions if tx.executed_at.date() <= as_of]

    asset_keys = {tx.asset_key for tx in transactions if tx.asset_key != "EUR"}
    assets = session.exec(select(MarketAsset).where(MarketAsset.asset_key.in_(asset_keys))).all()
    asset_map = {a.asset_key: a for a in assets}

    total_deposits_acc = Decimal("0")
    total_withdrawals_acc = Decimal("0")
    realized_acc = Decimal("0")
    gifts_acc = Decimal("0")

    positions_map: dict[str, dict] = {
        "EUR": {
            "asset_key": "EUR",
            "symbol": "EUR",
            "name": "Euros",
            "exchange": None,
            "total_amount": Decimal("0"),
            "total_cost": Decimal("0"),
            "total_buy_fees": Decimal("0"),
            "total_fees": Decimal("0"),
            "total_dividends": Decimal("0"),
        }
    }

    for tx in transactions:
        position_key = tx.asset_key

        if position_key not in positions_map:
            mp = asset_map.get(position_key)
            positions_map[position_key] = {
                "asset_key": tx.asset_key,
                "symbol": mp.symbol if mp else position_key,
                "name": mp.name if mp else None,
                "exchange": mp.exchange if mp else None,  
                "total_amount": Decimal("0"),
                "total_cost": Decimal("0"),
                "total_buy_fees": Decimal("0"),
                "total_fees": Decimal("0"),
                "total_dividends": Decimal("0"),
            }

        pos = positions_map[position_key]

        if tx.type == "DEPOSIT" and tx.asset_key == "EUR":
            net_deposit = tx.amount - tx.fees
            positions_map["EUR"]["total_amount"] += net_deposit
            total_deposits_acc += tx.amount

        elif tx.type == "WITHDRAW" and tx.asset_key == "EUR":
            net_withdraw = tx.amount + tx.fees
            positions_map["EUR"]["total_amount"] -= net_withdraw
            total_withdrawals_acc += tx.amount

        elif tx.type == "BUY":
            cost = (tx.amount * tx.price_per_unit) + tx.fees
            pos["total_amount"] += tx.amount
            pos["total_cost"] += cost
            pos["total_buy_fees"] += tx.fees
            pos["total_fees"] += tx.fees
            positions_map["EUR"]["total_amount"] -= cost

        elif tx.type == "DIVIDEND":
            proceeds = (tx.amount * tx.price_per_unit) - tx.fees
            positions_map["EUR"]["total_amount"] += proceeds
            pos["total_fees"] += tx.fees
            pos["total_dividends"] += proceeds

        elif tx.type == "GIFT":
            gift = (tx.amount * tx.price_per_unit) - tx.fees
            positions_map["EUR"]["total_amount"] += gift
            gifts_acc += gift

        elif tx.type == "SELL" and pos["total_amount"] > 0:
            fraction = min(tx.amount / pos["total_amount"], Decimal("1"))
            proceeds = (tx.amount * tx.price_per_unit) - tx.fees
            cost_removed = pos["total_cost"] * fraction
            realized_acc += proceeds - cost_removed
            pos["total_amount"] = max(pos["total_amount"] - tx.amount, Decimal("0"))
            pos["total_cost"] = max(pos["total_cost"] * (Decimal("1") - fraction), Decimal("0"))
            pos["total_fees"] += tx.fees
            positions_map["EUR"]["total_amount"] += proceeds

    positions: list[PositionResponse] = []

    for position_key, data in positions_map.items():
        asset_key = data.get("asset_key")

        if asset_key == "EUR":
            # Keep EUR cash even when negative so account valuation reflects
            # temporary cash deficit created by transaction ordering.
            eur_amount = data["total_amount"]
            if eur_amount == 0:
                continue
            positions.append(PositionResponse(
                symbol="EUR",
                exchange=None,
                name="Euros",
                asset_key="EUR",
                total_amount=eur_amount,
                average_buy_price=Decimal("1"),
                total_invested=round(eur_amount, 2),
                total_fees=Decimal("0"),
                fees_percentage=Decimal("0"),
                currency="EUR",
                current_price=Decimal("1"),
                current_value=round(eur_amount, 2),
                profit_loss=Decimal("0"),
                profit_loss_percentage=Decimal("0"),
            ))
            continue

        if data["total_amount"] <= 0:
            continue

        total_invested = data["total_cost"]
        avg_price = total_invested / data["total_amount"] if data["total_amount"] > 0 else Decimal("0")
        fees_pct = (data["total_buy_fees"] / total_invested * 100) if total_invested > 0 else Decimal("0")

        if preloaded_prices is not None:
            market_name = data.get("name") or asset_key
            current_price = preloaded_prices.get(asset_key)
        else:
            market_name, current_price = (
                get_stock_info(session, asset_key, db_only=db_only, as_of=as_of)
                if asset_key
                else (None, None)
            )

        current_value = profit_loss = profit_loss_pct = None
        if current_price is not None:
            current_value = data["total_amount"] * current_price
            profit_loss = current_value - total_invested
            profit_loss_pct = (profit_loss / total_invested * 100) if total_invested > 0 else Decimal("0")

        positions.append(PositionResponse(
            symbol=data.get("symbol") or position_key,
            exchange=data.get("exchange"),
            name=market_name or data.get("name"),
            asset_key=asset_key,
            total_amount=data["total_amount"],
            average_buy_price=round(avg_price, 4),
            total_invested=round(total_invested, 2),
            total_fees=round(data["total_fees"], 2),
            fees_percentage=round(fees_pct, 2),
            total_dividends=round(data["total_dividends"], 2),
            currency="EUR",
            current_price=current_price,
            current_value=round(current_value, 2) if current_value is not None else None,
            profit_loss=round(profit_loss, 2) if profit_loss is not None else None,
            profit_loss_percentage=round(profit_loss_pct, 2) if profit_loss_pct is not None else None,
        ))

    stock_positions = [p for p in positions if p.asset_key != "EUR"]
    fiat_positions = [p for p in positions if p.asset_key == "EUR"]
    total_invested_acc = sum(p.total_invested for p in stock_positions)
    total_fees_acc = sum(p.total_fees for p in stock_positions)

    # VALEUR is holdings-scoped: EUR cash lives in cash_balance, never folded into
    # portfolio value. This both removes the "Liquidités" double count and makes
    # VALEUR - INVESTI == P/L (cost basis / PRU), consistent with crypto.
    holdings_value_list = [p.current_value for p in stock_positions if p.current_value is not None]
    cash_value_list = [p.current_value for p in fiat_positions if p.current_value is not None]
    cash_balance_acc = sum(cash_value_list) if cash_value_list else Decimal("0")
    if holdings_value_list or cash_value_list:
        current_value_acc = sum(holdings_value_list) if holdings_value_list else Decimal("0")
    else:
        current_value_acc = None

    profit_loss_acc = profit_loss_pct_acc = None
    if current_value_acc is not None:
        profit_loss_acc = current_value_acc - total_invested_acc
        if total_invested_acc > 0:
            profit_loss_pct_acc = (profit_loss_acc / total_invested_acc * 100)

    total_dividends_acc = sum(
        v["total_dividends"] for k, v in positions_map.items() if k != "EUR"
    )

    # Realized P/L = closed-position gains (SELLs) + dividend income actually
    # received. Dividends are cash that left the position, so without folding them
    # in here they would only surface as extra cash, never as P/L.
    # Interest paid on the cash itself counts the same; a GIFT never does.
    realized_profit_loss_acc = (
        realized_acc + total_dividends_acc + positions_map["EUR"]["total_dividends"]
    )

    # Total P/L = latent + realized (which already includes dividends). Dividends
    # are counted exactly once, never double-counted into total.
    if profit_loss_acc is not None:
        total_profit_loss_acc = profit_loss_acc + realized_profit_loss_acc
    else:
        total_profit_loss_acc = realized_profit_loss_acc

    return AccountSummaryResponse(
        total_invested=round(total_invested_acc, 2),
        total_deposits=round(total_deposits_acc, 2),
        total_withdrawals=round(total_withdrawals_acc, 2),
        total_fees=round(total_fees_acc, 2),
        total_dividends=round(total_dividends_acc, 2),
        total_gifts=round(gifts_acc, 2),
        current_value=round(current_value_acc, 2) if current_value_acc is not None else None,
        cash_balance=round(cash_balance_acc, 2),
        profit_loss=round(profit_loss_acc, 2) if profit_loss_acc is not None else None,
        profit_loss_percentage=round(profit_loss_pct_acc, 2) if profit_loss_pct_acc is not None else None,
        realized_profit_loss=round(realized_profit_loss_acc, 2),
        total_profit_loss=round(total_profit_loss_acc, 2),
        positions=positions,
    )