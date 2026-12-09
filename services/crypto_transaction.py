"""Crypto transaction services — atomic ledger model."""

from decimal import Decimal
from datetime import datetime, date, timezone
from uuid import uuid4

from sqlmodel import Session, select

from models import CryptoAccount, CryptoTransaction
from models.market import MarketAsset
from models.enums import CryptoCompositeTransactionType, CryptoTransactionType, AssetType
from dtos import (
    CryptoTransactionCreate,
    CryptoTransactionUpdate,
    TransactionResponse,
    PositionResponse,
    AccountSummaryResponse,
)
from dtos.transaction import NegativeBalanceResponse
from dtos.crypto import CryptoCompositeTransactionCreate, CrossAccountTransferCreate, FIAT_ASSET_KEYS
from services.encryption import encrypt_data, decrypt_data, hash_index
from services.market import get_crypto_info, get_crypto_price, get_exchange_rate
from services.crypto_group_cost import split_group_cost
from services.transaction_origin import encrypt_origin, read_origin


def _decrypt_transaction(
    tx: CryptoTransaction, master_key: str
) -> TransactionResponse:
    asset_key = decrypt_data(tx.asset_key_enc, master_key)
    type_str = decrypt_data(tx.type_enc, master_key)
    amount = Decimal(decrypt_data(tx.amount_enc, master_key))
    price = Decimal(decrypt_data(tx.price_per_unit_enc, master_key))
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

    total_cost = amount * price
    is_fee_row = type_str == CryptoTransactionType.FEE.value
    fees = total_cost if is_fee_row else Decimal("0")

    return TransactionResponse(
        id=tx.uuid,
        asset_key=asset_key,
        type=type_str,
        amount=amount,
        price_per_unit=price,
        fees=fees,
        executed_at=executed_at,
        currency="EUR",
        total_cost=total_cost,
        fees_percentage=Decimal("100") if is_fee_row else Decimal("0"),
        group_uuid=tx.group_uuid,
        origin=read_origin(tx, master_key),
    )


def _fee_price_per_unit(session: Session, fee_sym: str, as_of: date) -> Decimal:
    """EUR price for a FEE row at creation time.

    Fiat fees are always 1:1... except non-EUR fiat, priced like any other
    fiat balance (see get_crypto_account_summary). Crypto fees use the
    cached DB price for the day; unknown prices fall back to 0 (no network
    call at transaction-creation time).
    """
    sym_upper = fee_sym.upper()
    if sym_upper in FIAT_ASSET_KEYS:
        return Decimal("1") if sym_upper == "EUR" else get_exchange_rate(session, sym_upper, "EUR", db_only=True)
    return get_crypto_price(session, fee_sym, as_of=as_of, db_only=True) or Decimal("0")


def create_crypto_transaction(
    session: Session,
    data: CryptoTransactionCreate,
    master_key: str,
    group_uuid: str | None = None,
    auto_provision: bool = False,
    origin: str | None = None,
) -> TransactionResponse:
    """`auto_provision` marks a EUR leg the app wrote itself beside another row
    of the same group: it never stands for a transfer from the bank."""

    account_bidx = hash_index(data.account_id, master_key)

    if data.type == CryptoTransactionType.GIFT:
        data.asset_key, data.price_per_unit = "EUR", Decimal("1")

    asset_key_enc = encrypt_data(data.asset_key.upper(), master_key)
    type_enc = encrypt_data(data.type.value, master_key)
    amount_enc = encrypt_data(str(data.amount), master_key)
    price_enc = encrypt_data(str(data.price_per_unit), master_key)
    exec_at_enc = encrypt_data(data.executed_at.isoformat(), master_key)

    notes_enc = encrypt_data(data.notes, master_key) if data.notes else None
    tx_hash_enc = encrypt_data(data.tx_hash, master_key) if data.tx_hash else None

    transaction = CryptoTransaction(
        account_id_bidx=account_bidx,
        asset_key_enc=asset_key_enc,
        type_enc=type_enc,
        amount_enc=amount_enc,
        price_per_unit_enc=price_enc,
        executed_at_enc=exec_at_enc,
        notes_enc=notes_enc,
        tx_hash_enc=tx_hash_enc,
        group_uuid=group_uuid,
        is_auto_provision=auto_provision,
        origin_enc=encrypt_origin(origin, master_key),
    )

    session.add(transaction)
    session.commit()
    session.refresh(transaction)

    return _decrypt_transaction(transaction, master_key)


def create_composite_crypto_transaction(
    session: Session,
    data: CryptoCompositeTransactionCreate,
    master_key: str,
    origin: str | None = None,
) -> list[TransactionResponse]:
    group = str(uuid4())
    rows: list[TransactionResponse] = []
    composite_type = CryptoCompositeTransactionType.normalize(data.type)

    if composite_type == CryptoCompositeTransactionType.GIFT and data.asset_key.upper() in FIAT_ASSET_KEYS:
        gift = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key="EUR",
            type=CryptoTransactionType.GIFT,
            amount=data.amount,
            price_per_unit=Decimal("1"),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, gift, master_key, group_uuid=group, origin=origin))
        return rows

    # A crypto received as a gift is written as a crypto deposit whose euros were
    # offered: its value enters the account and becomes its cost basis, but the
    # user paid none of it in.
    if composite_type in (CryptoCompositeTransactionType.CRYPTO_DEPOSIT, CryptoCompositeTransactionType.GIFT):
        eur_amount = data.eur_amount or Decimal("0")
        if eur_amount == Decimal("0") and data.asset_key not in FIAT_ASSET_KEYS:
            price = get_crypto_price(session, data.asset_key, as_of=data.executed_at.date()) or Decimal("0")
            eur_amount = data.amount * price

        fiat_deposit = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key="EUR",
            type=(
                CryptoTransactionType.GIFT
                if composite_type == CryptoCompositeTransactionType.GIFT
                else CryptoTransactionType.DEPOSIT
            ),
            amount=eur_amount,
            price_per_unit=Decimal("1"),
            executed_at=data.executed_at,
            notes=data.notes,
        )
        # The app funds the purchase itself: this EUR never came from the bank.
        rows.append(
            create_crypto_transaction(session, fiat_deposit, master_key, group_uuid=group, auto_provision=True, origin=origin)
        )

        buy = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=data.asset_key,
            type=CryptoTransactionType.BUY,
            amount=data.amount,
            price_per_unit=Decimal("0"),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, buy, master_key, group_uuid=group, origin=origin))

        spend_eur = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key="EUR",
            type=CryptoTransactionType.SPEND,
            amount=eur_amount,
            price_per_unit=Decimal("1"),
            executed_at=data.executed_at,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, spend_eur, master_key, group_uuid=group, origin=origin))
        return rows

    if composite_type in (
        CryptoCompositeTransactionType.FIAT_WITHDRAW, 
        CryptoCompositeTransactionType.FIAT_DEPOSIT
    ):
        withdraw = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key="EUR",
            type=CryptoTransactionType.WITHDRAW if composite_type == CryptoCompositeTransactionType.FIAT_WITHDRAW else CryptoTransactionType.DEPOSIT,
            amount=data.amount,
            price_per_unit=Decimal("1"),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, withdraw, master_key, group_uuid=group, origin=origin))
        return rows
    

    if composite_type in (
        CryptoCompositeTransactionType.REWARD,
        CryptoCompositeTransactionType.TRANSFER,
    ):
        single = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=data.asset_key,
            type=CryptoTransactionType.REWARD if composite_type == CryptoCompositeTransactionType.REWARD else CryptoTransactionType.TRANSFER,
            amount=data.amount,
            price_per_unit=Decimal("0"),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, single, master_key, group_uuid=group, origin=origin))
        return rows

    if composite_type == CryptoCompositeTransactionType.SELL_TO_FIAT:
        fiat_symbol = (data.quote_asset_key or "EUR").upper()
        fiat_amount = data.eur_amount or data.quote_amount or Decimal("0")
        
        if fiat_amount == Decimal("0") and data.asset_key not in FIAT_ASSET_KEYS:
            price = get_crypto_price(session, data.asset_key, as_of=data.executed_at.date()) or Decimal("0")
            fiat_amount = data.amount * price

        spend_crypto = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=data.asset_key,
            type=CryptoTransactionType.SPEND,
            amount=data.amount,
            price_per_unit=Decimal("0"),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, spend_crypto, master_key, group_uuid=group, origin=origin))

        if fiat_amount > 0:
            fiat_price = (
                Decimal("1")
                if fiat_symbol == "EUR"
                else get_exchange_rate(session, fiat_symbol, "EUR")
            )
            deposit_fiat = CryptoTransactionCreate(
                account_id=data.account_id,
                asset_key=fiat_symbol,
                type=CryptoTransactionType.DEPOSIT,
                amount=fiat_amount,
                price_per_unit=fiat_price,
                executed_at=data.executed_at,
                tx_hash=data.tx_hash,
                notes=data.notes,
            )
            # The proceeds of the sale, credited on the platform itself.
            rows.append(
                create_crypto_transaction(session, deposit_fiat, master_key, group_uuid=group, auto_provision=True, origin=origin)
            )

        fee_sym = (data.fee_asset_key or "").upper()
        fee_qty = data.fee_amount or Decimal("0")
        if fee_sym and fee_sym not in FIAT_ASSET_KEYS and fee_qty > 0:
            fee_row = CryptoTransactionCreate(
                account_id=data.account_id,
                asset_key=fee_sym,
                type=CryptoTransactionType.FEE,
                amount=fee_qty,
                price_per_unit=_fee_price_per_unit(session, fee_sym, data.executed_at.date()),
                executed_at=data.executed_at,
                tx_hash=data.tx_hash,
                notes=data.notes,
            )
            rows.append(create_crypto_transaction(session, fee_row, master_key, group_uuid=group, origin=origin))

        return rows

    if composite_type == CryptoCompositeTransactionType.FEE:
        fee_row = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=data.asset_key,
            type=CryptoTransactionType.FEE,
            amount=data.amount,
            price_per_unit=_fee_price_per_unit(session, data.asset_key, data.executed_at.date()),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, fee_row, master_key, group_uuid=group, origin=origin))
        return rows

    if composite_type == CryptoCompositeTransactionType.EXIT:
        transfer = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=data.asset_key,
            type=CryptoTransactionType.TRANSFER,
            amount=data.amount,
            price_per_unit=Decimal("0"),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, transfer, master_key, group_uuid=group, origin=origin))

        fee_sym = (data.fee_asset_key or "").upper()
        fee_qty = data.fee_amount or Decimal("0")
        if fee_sym and fee_sym not in FIAT_ASSET_KEYS and fee_qty > 0:
            fee_row = CryptoTransactionCreate(
                account_id=data.account_id,
                asset_key=fee_sym,
                type=CryptoTransactionType.FEE,
                amount=fee_qty,
                price_per_unit=_fee_price_per_unit(session, fee_sym, data.executed_at.date()),
                executed_at=data.executed_at,
            )
            rows.append(create_crypto_transaction(session, fee_row, master_key, group_uuid=group, origin=origin))
        return rows

    eur_amount = data.eur_amount or Decimal("0")
    quote_sym = (data.quote_asset_key or "").upper()
    quote_qty = data.quote_amount or Decimal("0")

    if eur_amount == Decimal("0"):
        if quote_sym and quote_qty > 0 and quote_sym not in FIAT_ASSET_KEYS:
            price = get_crypto_price(session, quote_sym, as_of=data.executed_at.date()) or Decimal("0")
            eur_amount = quote_qty * price
        elif data.asset_key not in FIAT_ASSET_KEYS:
            price = get_crypto_price(session, data.asset_key, as_of=data.executed_at.date()) or Decimal("0")
            eur_amount = data.amount * price

    fee_sym = (data.fee_asset_key or "").upper()
    fee_qty = data.fee_amount or Decimal("0")
    has_crypto_fee = bool(fee_sym and fee_sym not in FIAT_ASSET_KEYS and fee_qty > 0)

    if data.fee_included:
        extra_fee_eur = Decimal("0")
    else:
        if has_crypto_fee:
            if data.fee_eur and data.fee_eur > 0:
                extra_fee_eur = data.fee_eur
            elif data.fee_percentage and data.fee_percentage > 0:
                extra_fee_eur = eur_amount * data.fee_percentage / Decimal("100")
            else:
                fee_price = get_crypto_price(session, fee_sym, as_of=data.executed_at.date()) or Decimal("0")
                extra_fee_eur = fee_qty * fee_price
        else:
            extra_fee_eur = data.fee_eur or Decimal("0")

    total_cost_eur = eur_amount + extra_fee_eur

    primary = CryptoTransactionCreate(
        account_id=data.account_id,
        asset_key=data.asset_key,
        type=CryptoTransactionType.BUY,
        amount=data.amount,
        price_per_unit=Decimal("0"),
        executed_at=data.executed_at,
        tx_hash=data.tx_hash,
        notes=data.notes,
    )
    rows.append(create_crypto_transaction(session, primary, master_key, group_uuid=group, origin=origin))

    if quote_sym and quote_qty > 0:
        if quote_sym in FIAT_ASSET_KEYS:
            spend_amount = quote_qty if has_crypto_fee else (quote_qty + extra_fee_eur)
            spend_price = Decimal("1")
        else:
            spend_amount = quote_qty
            spend_price = Decimal("0")

        spend = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=quote_sym,
            type=CryptoTransactionType.SPEND,
            amount=spend_amount,
            price_per_unit=spend_price,
            executed_at=data.executed_at,
        )
        rows.append(create_crypto_transaction(session, spend, master_key, group_uuid=group, origin=origin))

    need_anchor = (
        (quote_sym and quote_sym not in FIAT_ASSET_KEYS)
        or (has_crypto_fee and not data.fee_included)
    )
    if need_anchor:
        anchor = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key="EUR",
            type=CryptoTransactionType.ANCHOR,
            amount=total_cost_eur,
            price_per_unit=Decimal("1"),
            executed_at=data.executed_at,
        )
        rows.append(create_crypto_transaction(session, anchor, master_key, group_uuid=group, origin=origin))

    if has_crypto_fee:
        fee_row = CryptoTransactionCreate(
            account_id=data.account_id,
            asset_key=fee_sym,
            type=CryptoTransactionType.FEE,
            amount=fee_qty,
            price_per_unit=_fee_price_per_unit(session, fee_sym, data.executed_at.date()),
            executed_at=data.executed_at,
        )
        rows.append(create_crypto_transaction(session, fee_row, master_key, group_uuid=group, origin=origin))

    return rows


def _compute_asset_key_pru(
    session: Session,
    account_uuid: str,
    asset_key: str,
    master_key: str,
) -> Decimal:
    """
    Compute the PRU (average cost basis per unit) for a single asset key in an
    account by replaying all transactions chronologically.
    Returns 0 if the position doesn't exist or has no cost basis.
    """
    asset_key_up = asset_key.upper()
    account_bidx = hash_index(account_uuid, master_key)

    raw_txs = session.exec(
        select(CryptoTransaction).where(
            CryptoTransaction.account_id_bidx == account_bidx
        )
    ).all()
    transactions = [_decrypt_transaction(tx, master_key) for tx in raw_txs]
    transactions.sort(key=lambda x: x.executed_at)

    # Build group-level anchor costs (ANCHOR + fiat SPEND) to attribute
    # to BUY rows — same logic as get_crypto_account_summary.
    anchor_by_group: dict[str, Decimal] = {}
    fiat_spend_by_group: dict[str, Decimal] = {}
    for tx in transactions:
        if tx.group_uuid:
            if tx.type == CryptoTransactionType.ANCHOR.value:
                anchor_by_group.setdefault(tx.group_uuid, Decimal("0"))
                anchor_by_group[tx.group_uuid] += tx.amount * tx.price_per_unit
            elif tx.type == CryptoTransactionType.SPEND.value and tx.asset_key in FIAT_ASSET_KEYS:
                fiat_spend_by_group.setdefault(tx.group_uuid, Decimal("0"))
                fiat_spend_by_group[tx.group_uuid] += tx.amount * tx.price_per_unit

    buy_group_cost = split_group_cost(
        (
            (tx.id, tx.group_uuid, tx.asset_key, tx.amount)
            for tx in transactions
            if tx.type == CryptoTransactionType.BUY.value and tx.group_uuid
        ),
        {**fiat_spend_by_group, **anchor_by_group},
    )

    total_amount = Decimal("0")
    cost_basis = Decimal("0")

    for tx in transactions:
        if tx.asset_key != asset_key_up:
            continue
        match tx.type:
            case CryptoTransactionType.BUY.value:
                group_cost = buy_group_cost.get(tx.id, tx.amount * tx.price_per_unit)
                prev = total_amount
                total_amount += tx.amount
                if prev < 0 and tx.amount > 0:
                    surviving = max(total_amount, Decimal("0"))
                    cost_basis += group_cost * (surviving / tx.amount)
                else:
                    cost_basis += group_cost
            case CryptoTransactionType.REWARD.value | CryptoTransactionType.DEPOSIT.value | CryptoTransactionType.GIFT.value:
                total_amount += tx.amount
            case CryptoTransactionType.SPEND.value | CryptoTransactionType.TRANSFER.value:
                if total_amount > 0:
                    fraction = min(tx.amount / total_amount, Decimal("1"))
                    cost_basis -= cost_basis * fraction
                    if cost_basis < 0:
                        cost_basis = Decimal("0")
                # Always subtract quantity — allows negative balance when SPEND
                # precedes BUY, so subsequent BUY correctly nets the position.
                total_amount -= tx.amount
            case CryptoTransactionType.WITHDRAW.value:
                # Mirror get_crypto_account_summary: taxable crypto outbound
                # removes cost basis proportionally; fiat only reduces quantity.
                if asset_key_up not in FIAT_ASSET_KEYS and total_amount > 0:
                    fraction = min(tx.amount / total_amount, Decimal("1"))
                    cost_basis -= cost_basis * fraction
                    if cost_basis < 0:
                        cost_basis = Decimal("0")
                total_amount -= tx.amount
            case CryptoTransactionType.FEE.value:
                total_amount -= tx.amount

    if total_amount <= 0:
        return Decimal("0")
    return cost_basis / total_amount


def create_cross_account_transfer(
    session: Session,
    data: "CrossAccountTransferCreate",
    user_uuid: str,
    master_key: str,
    origin: str | None = None,
) -> list[TransactionResponse]:
    """
    Create a cross-account crypto transfer.
    Emits:
      - TRANSFER row (outbound, neutral) in the source account.
      - ANCHOR + BUY rows in the destination account (= CRYPTO_DEPOSIT
        pattern), anchored to the book value leaving the source account
        (quantity × PRU of source), so cost basis carries over correctly.
      - Optional FEE row in the source account for on-chain / gas fees.
    All rows share the same group_uuid for traceability.
    """
    from services.crypto_account import get_crypto_account as _get_account

    src = _get_account(session, data.from_account_id, user_uuid, master_key)
    if not src:
        raise ValueError("Compte source introuvable ou acces refuse")

    dst = _get_account(session, data.to_account_id, user_uuid, master_key)
    if not dst:
        raise ValueError("Compte destination introuvable ou acces refuse")

    if data.from_account_id == data.to_account_id:
        raise ValueError("Les comptes source et destination doivent etre differents")

    pru = _compute_asset_key_pru(session, data.from_account_id, data.asset_key, master_key)
    book_value = (data.amount * pru).quantize(Decimal("0.01"))

    group = str(uuid4())
    rows: list[TransactionResponse] = []

    # 1. Outbound TRANSFER in source account
    tx_out = CryptoTransactionCreate(
        account_id=data.from_account_id,
        asset_key=data.asset_key,
        type=CryptoTransactionType.TRANSFER,
        amount=data.amount,
        price_per_unit=Decimal("0"),
        executed_at=data.executed_at,
        tx_hash=data.tx_hash,
        notes=data.notes,
    )
    rows.append(create_crypto_transaction(session, tx_out, master_key, group_uuid=group, origin=origin))

    # 2a. ANCHOR in destination — establishes cost basis equal to the
    #     book value that left the source account (quantity × PRU_source).
    #     Always emitted (even at 0 for a zero-cost-basis asset such as a
    #     staking reward) so the BUY+ANCHOR/no-SPEND-or-DEPOSIT shape stays a
    #     reliable transfer signature for _compute_daily_net_flow.
    anchor_in = CryptoTransactionCreate(
        account_id=data.to_account_id,
        asset_key="EUR",
        type=CryptoTransactionType.ANCHOR,
        amount=book_value,
        price_per_unit=Decimal("1"),
        executed_at=data.executed_at,
        notes=data.notes,
    )
    rows.append(create_crypto_transaction(session, anchor_in, master_key, group_uuid=group, origin=origin))

    # 2b. Inbound BUY (price=0) in destination — quantity row paired with anchor
    tx_in = CryptoTransactionCreate(
        account_id=data.to_account_id,
        asset_key=data.asset_key,
        type=CryptoTransactionType.BUY,
        amount=data.amount,
        price_per_unit=Decimal("0"),
        executed_at=data.executed_at,
        tx_hash=data.tx_hash,
        notes=data.notes,
    )
    rows.append(create_crypto_transaction(session, tx_in, master_key, group_uuid=group, origin=origin))

    # 3. Optional on-chain fee row in source account
    fee_sym = (data.fee_asset_key or "").upper()
    fee_qty = data.fee_amount or Decimal("0")
    if fee_sym and fee_qty > 0:
        fee_row = CryptoTransactionCreate(
            account_id=data.from_account_id,
            asset_key=fee_sym,
            type=CryptoTransactionType.FEE,
            amount=fee_qty,
            price_per_unit=_fee_price_per_unit(session, fee_sym, data.executed_at.date()),
            executed_at=data.executed_at,
            tx_hash=data.tx_hash,
            notes=data.notes,
        )
        rows.append(create_crypto_transaction(session, fee_row, master_key, group_uuid=group, origin=origin))

    return rows


def _account_owned_by_user(
    session: Session,
    account_id_bidx: str,
    user_uuid: str,
    master_key: str,
) -> bool:
    """Check that account_id_bidx belongs to one of the user's crypto accounts."""
    user_bidx = hash_index(user_uuid, master_key)
    accounts = session.exec(
        select(CryptoAccount).where(CryptoAccount.user_uuid_bidx == user_bidx)
    ).all()
    return any(hash_index(acc.uuid, master_key) == account_id_bidx for acc in accounts)


def get_crypto_transaction(
    session: Session,
    transaction_uuid: str,
    user_uuid: str,
    master_key: str,
) -> TransactionResponse | None:
    transaction = session.get(CryptoTransaction, transaction_uuid)
    if not transaction:
        return None
    if not _account_owned_by_user(session, transaction.account_id_bidx, user_uuid, master_key):
        return None
    return _decrypt_transaction(transaction, master_key)


class ImmutableLegError(ValueError):
    """A change only the whole operation can make."""


_CASH_IN_TYPES = {CryptoTransactionType.DEPOSIT.value, CryptoTransactionType.GIFT.value}


def _retype_cash_in(session: Session, transaction: CryptoTransaction, new_type: str, master_key: str) -> None:
    """Turn a euro deposit into a gift or back: whose money it was is the only
    thing a type change may say. Both shapes are ones a composite action writes;
    the proceeds of a sale are no money coming in, and stay a deposit."""
    current = decrypt_data(transaction.type_enc, master_key)
    if current == new_type:
        return
    if (
        current not in _CASH_IN_TYPES
        or new_type not in _CASH_IN_TYPES
        or decrypt_data(transaction.asset_key_enc, master_key).upper() != "EUR"
    ):
        raise ImmutableLegError(
            "Seul un dépôt d'euros peut devenir un cadeau, ou l'inverse : "
            "supprimez l'opération et recréez-la."
        )
    if transaction.group_uuid:
        siblings = session.exec(
            select(CryptoTransaction).where(
                CryptoTransaction.group_uuid == transaction.group_uuid,
                CryptoTransaction.uuid != transaction.uuid,
            )
        ).all()
        if any(
            decrypt_data(row.type_enc, master_key) == CryptoTransactionType.SPEND.value
            and decrypt_data(row.asset_key_enc, master_key).upper() not in FIAT_ASSET_KEYS
            for row in siblings
        ):
            raise ImmutableLegError("Le produit d'une vente reste un dépôt : ce n'est pas un cadeau.")
    transaction.type_enc = encrypt_data(new_type, master_key)


def update_crypto_transaction(
    session: Session,
    transaction: CryptoTransaction,
    data: CryptoTransactionUpdate,
    user_uuid: str,
    master_key: str,
) -> TransactionResponse | None:
    if not _account_owned_by_user(session, transaction.account_id_bidx, user_uuid, master_key):
        return None

    if data.type is not None:
        _retype_cash_in(session, transaction, data.type.value, master_key)
    if data.amount is not None:
        if decrypt_data(transaction.type_enc, master_key) != CryptoTransactionType.ANCHOR.value:
            raise ImmutableLegError(
                "Seule la valeur en euros d'une opération se modifie : "
                "supprimez l'opération et recréez-la."
            )
        transaction.amount_enc = encrypt_data(str(data.amount), master_key)
    if data.executed_at is not None:
        transaction.executed_at_enc = encrypt_data(data.executed_at.isoformat(), master_key)
        # Propagate the new date to all sibling transactions in the same group
        if transaction.group_uuid:
            siblings = session.exec(
                select(CryptoTransaction).where(
                    CryptoTransaction.group_uuid == transaction.group_uuid,
                    CryptoTransaction.uuid != transaction.uuid,
                )
            ).all()
            new_date_enc = encrypt_data(data.executed_at.isoformat(), master_key)
            for sibling in siblings:
                sibling.executed_at_enc = new_date_enc
                session.add(sibling)
    if data.notes is not None:
        transaction.notes_enc = encrypt_data(data.notes, master_key)
    if data.tx_hash is not None:
        transaction.tx_hash_enc = encrypt_data(data.tx_hash, master_key)

    session.add(transaction)
    session.commit()
    session.refresh(transaction)

    return _decrypt_transaction(transaction, master_key)


def delete_crypto_transaction(
    session: Session,
    transaction_uuid: str,
    user_uuid: str,
    master_key: str,
) -> bool:
    transaction = session.get(CryptoTransaction, transaction_uuid)
    if not transaction:
        return False
    if not _account_owned_by_user(session, transaction.account_id_bidx, user_uuid, master_key):
        return False

    if transaction.group_uuid:
        grouped_transactions = session.exec(
            select(CryptoTransaction).where(
                CryptoTransaction.group_uuid == transaction.group_uuid,
            )
        ).all()
        for grouped_transaction in grouped_transactions:
            session.delete(grouped_transaction)
    else:
        session.delete(transaction)

    session.commit()
    return True


def get_account_transactions(
    session: Session,
    account_uuid: str,
    master_key: str,
) -> list[TransactionResponse]:
    account_bidx = hash_index(account_uuid, master_key)

    transactions = session.exec(
        select(CryptoTransaction).where(
            CryptoTransaction.account_id_bidx == account_bidx
        )
    ).all()

    decoded = [_decrypt_transaction(tx, master_key) for tx in transactions]

    asset_keys = {tx.asset_key for tx in decoded if tx.asset_key}
    market_map: dict = {}
    if asset_keys:
        market_assets = session.exec(
            select(MarketAsset).where(MarketAsset.asset_key.in_(asset_keys))
        ).all()
        from services.market import get_latest_price
        for ma in market_assets:
            latest = get_latest_price(session, ma.id)
            market_map[ma.asset_key] = {"name": ma.name, "current_price": latest}

    for tx in decoded:
        info = market_map.get(tx.asset_key)
        if info and tx.type != "ANCHOR":
            tx.current_price = info["current_price"]
            if tx.current_price and tx.amount:
                tx.current_value = tx.amount * tx.current_price
                if tx.total_cost and tx.total_cost > 0:
                    tx.profit_loss = tx.current_value - tx.total_cost
                    tx.profit_loss_percentage = (tx.profit_loss / tx.total_cost) * 100

    decoded.sort(key=lambda tx: tx.executed_at, reverse=True)
    return decoded


# Rounding dust left by fees taken in the traded asset is not a missing transaction.
NEGATIVE_BALANCE_TOLERANCE = Decimal("-0.00000001")


def get_crypto_account_summary(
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

    anchor_by_group: dict[str, Decimal] = {}
    fiat_spend_by_group: dict[str, Decimal] = {}
    fiat_deposit_by_group: dict[str, Decimal] = {}
    cost_removed_by_group: dict[str, Decimal] = {}
    groups_with_crypto_spend: set[str] = set()
    for tx in transactions:
        if tx.group_uuid:
            if tx.type == "ANCHOR":
                anchor_by_group.setdefault(tx.group_uuid, Decimal("0"))
                anchor_by_group[tx.group_uuid] += tx.amount * tx.price_per_unit
            elif tx.type == "SPEND" and tx.asset_key in FIAT_ASSET_KEYS:
                fiat_spend_by_group.setdefault(tx.group_uuid, Decimal("0"))
                fiat_spend_by_group[tx.group_uuid] += tx.amount * tx.price_per_unit
            elif tx.type == "SPEND" and tx.asset_key not in FIAT_ASSET_KEYS:
                groups_with_crypto_spend.add(tx.group_uuid)
            elif tx.type == "DEPOSIT" and tx.asset_key in FIAT_ASSET_KEYS:
                # Fiat received in a group; the proceeds side of a sell-to-fiat.
                fiat_deposit_by_group.setdefault(tx.group_uuid, Decimal("0"))
                fiat_deposit_by_group[tx.group_uuid] += tx.amount * tx.price_per_unit

    buy_group_cost = split_group_cost(
        (
            (tx.id, tx.group_uuid, tx.asset_key, tx.amount)
            for tx in transactions
            if tx.type == "BUY" and tx.group_uuid
        ),
        {**fiat_spend_by_group, **anchor_by_group},
    )

    positions_map: dict[str, dict] = {}
    # A crypto disposal larger than the ledger's balance has no known cost for
    # the uncovered part: only the covered share of its proceeds is realized.
    spent_by_group: dict[str, Decimal] = {}
    covered_by_group: dict[str, Decimal] = {}
    negative_by_asset: dict[str, dict] = {}

    for tx in transactions:
        asset_key = tx.asset_key
        if asset_key not in positions_map:
            positions_map[asset_key] = {
                "symbol": asset_key,
                "total_amount": Decimal("0"),
                "cost_basis": Decimal("0"),
                "fees_eur": Decimal("0"),
            }
        pos = positions_map[asset_key]
        tx_cost = tx.amount * tx.price_per_unit

        match tx.type:
            case "BUY":
                group_cost = buy_group_cost.get(tx.id, tx_cost)
                prev_amount = pos["total_amount"]
                pos["total_amount"] += tx.amount
                if prev_amount < 0 and tx.amount > 0:
                    surviving = max(pos["total_amount"], Decimal("0"))
                    pos["cost_basis"] += group_cost * (surviving / tx.amount)
                else:
                    pos["cost_basis"] += group_cost
            case "REWARD" | "DEPOSIT" | "GIFT":
                pos["total_amount"] += tx.amount
            case "ANCHOR":
                pass
            case "SPEND" | "TRANSFER":
                if pos["total_amount"] > 0:
                    # Normal case: reduce cost basis proportionally
                    fraction = tx.amount / pos["total_amount"]
                    if fraction > Decimal("1"):
                        fraction = Decimal("1")
                    cost_removed = pos["cost_basis"] * fraction
                    pos["cost_basis"] -= cost_removed
                    if pos["cost_basis"] < 0:
                        pos["cost_basis"] = Decimal("0")
                    # A crypto SPEND in a group is a disposal (sale or swap): track the
                    # basis it removes so realized P/L = proceeds − cost_removed. TRANSFER
                    # is a move, not a sale → excluded.
                    if tx.type == "SPEND" and tx.group_uuid and tx.asset_key not in FIAT_ASSET_KEYS:
                        cost_removed_by_group.setdefault(tx.group_uuid, Decimal("0"))
                        cost_removed_by_group[tx.group_uuid] += cost_removed
                if tx.type == "SPEND" and tx.group_uuid and tx.asset_key not in FIAT_ASSET_KEYS:
                    held = max(pos["total_amount"], Decimal("0"))
                    spent_by_group[tx.group_uuid] = spent_by_group.get(tx.group_uuid, Decimal("0")) + tx.amount
                    covered_by_group[tx.group_uuid] = covered_by_group.get(tx.group_uuid, Decimal("0")) + min(held, tx.amount)
                pos["total_amount"] -= tx.amount
            case "FEE":
                pos["total_amount"] -= tx.amount
                pos["fees_eur"] += tx_cost
            case "WITHDRAW":
                if tx.asset_key in FIAT_ASSET_KEYS:
                    # Fiat withdrawal (exchange -> bank): no crypto cost-basis impact.
                    pos["total_amount"] -= tx.amount
                else:
                    # Taxable outbound crypto: remove cost basis proportionally.
                    if pos["total_amount"] > 0:
                        fraction = tx.amount / pos["total_amount"]
                        if fraction > Decimal("1"):
                            fraction = Decimal("1")
                        pos["cost_basis"] -= pos["cost_basis"] * fraction
                        if pos["cost_basis"] < 0:
                            pos["cost_basis"] = Decimal("0")
                    pos["total_amount"] -= tx.amount
            case _:
                pass

        if asset_key not in FIAT_ASSET_KEYS and pos["total_amount"] < NEGATIVE_BALANCE_TOLERANCE:
            event = negative_by_asset.setdefault(
                asset_key, {"since": tx.executed_at, "shortfall": Decimal("0"), "groups": set()}
            )
            event["shortfall"] = max(event["shortfall"], -pos["total_amount"])
            if tx.type == "SPEND" and tx.group_uuid:
                event["groups"].add(tx.group_uuid)

    positions = []
    for asset_key, data in positions_map.items():
        if data["total_amount"] < Decimal("0") and asset_key in FIAT_ASSET_KEYS:
            pass
        elif data["total_amount"] <= Decimal("0"):
            continue

        total_invested = data["cost_basis"]
        fees_eur = data["fees_eur"]
        total_amount = data["total_amount"]
        avg_price = total_invested / total_amount if total_amount > 0 else Decimal("0")
        fees_pct = (fees_eur / total_invested * 100) if total_invested > 0 else Decimal("0")

        if asset_key in FIAT_ASSET_KEYS:
            name = asset_key
            if asset_key == "EUR":
                current_price = Decimal("1")
            elif preloaded_prices is not None:
                current_price = preloaded_prices.get(asset_key)
            else:
                current_price = get_exchange_rate(session, asset_key, "EUR", db_only=db_only)
        else:
            if preloaded_prices is not None:
                current_price = preloaded_prices.get(asset_key)
                name = asset_key
            else:
                name, current_price = get_crypto_info(session, asset_key, as_of=as_of, db_only=db_only)

        current_value = profit_loss = profit_loss_pct = None
        if current_price:
            current_value = total_amount * current_price
            if total_invested > 0:
                profit_loss = current_value - total_invested
                profit_loss_pct = (profit_loss / total_invested * 100)

        positions.append(
            PositionResponse(
                symbol=asset_key,
                asset_key=asset_key,
                name=name,
                total_amount=total_amount,
                average_buy_price=round(avg_price, 4),
                total_invested=round(total_invested, 2),
                total_fees=round(fees_eur, 2),
                fees_percentage=round(fees_pct, 2),
                currency="EUR",
                current_price=current_price,
                current_value=round(current_value, 2) if current_value is not None else None,
                profit_loss=round(profit_loss, 2) if profit_loss is not None else None,
                profit_loss_percentage=round(profit_loss_pct, 2) if profit_loss_pct is not None else None,
            )
        )

    total_deposits_acc = Decimal("0")
    total_withdrawals_acc = Decimal("0")
    gifts_acc = Decimal("0")
    for tx in transactions:
        if tx.type == "GIFT":
            gifts_acc += tx.amount * tx.price_per_unit
        elif tx.type == "DEPOSIT" and tx.asset_key in FIAT_ASSET_KEYS:
            # External wire IN — only if NOT part of a crypto-sale (SELL_TO_FIAT) group
            if not tx.group_uuid or tx.group_uuid not in groups_with_crypto_spend:
                total_deposits_acc += tx.amount * tx.price_per_unit
        elif tx.type == "WITHDRAW" and tx.asset_key in FIAT_ASSET_KEYS:
            total_withdrawals_acc += tx.amount * tx.price_per_unit

    crypto_positions = [p for p in positions if p.asset_key not in FIAT_ASSET_KEYS]
    fiat_positions = [p for p in positions if p.asset_key in FIAT_ASSET_KEYS]

    total_invested_acc = sum(p.total_invested for p in crypto_positions)
    total_fees_acc = sum(p.total_fees for p in crypto_positions)

    # VALEUR is holdings-scoped: idle fiat cash lives in cash_balance, never folded
    # into portfolio value (so VALEUR - INVESTI == P/L). current_value stays None only
    # for a truly empty account (no valued position at all).
    holdings_value_list = [p.current_value for p in crypto_positions if p.current_value is not None]
    cash_value_list = [p.current_value for p in fiat_positions if p.current_value is not None]
    cash_balance_acc = sum(cash_value_list) if cash_value_list else Decimal("0")
    if holdings_value_list or cash_value_list:
        current_value_acc = sum(holdings_value_list) if holdings_value_list else Decimal("0")
    else:
        current_value_acc = None

    # Account P/L is measured on cost basis (PRU): it equals the sum of the positions'
    # P/L and reconciles with the "Investi" card. Using net external deposits instead
    # would diverge whenever realized gains are reinvested (cost basis > money wired in).
    crypto_profit_loss = [p.profit_loss for p in crypto_positions if p.profit_loss is not None]
    profit_loss_acc = profit_loss_pct_acc = None
    if current_value_acc is not None:
        profit_loss_acc = sum(crypto_profit_loss) if crypto_profit_loss else Decimal("0")
        if total_invested_acc > 0:
            profit_loss_pct_acc = (profit_loss_acc / total_invested_acc * 100)

    # Realized P/L: for each disposal group, proceeds − cost removed. Proceeds is the
    # fiat received (sell-to-fiat) or the EUR anchor (crypto→crypto swap). Transfers and
    # outbound WITHDRAW carry no proceeds and never reach cost_removed_by_group.
    realized_acc = Decimal("0")
    excluded_by_group: dict[str, Decimal] = {}
    for group in groups_with_crypto_spend:
        if group in fiat_deposit_by_group:
            proceeds = fiat_deposit_by_group[group]
        elif group in anchor_by_group:
            proceeds = anchor_by_group[group]
        else:
            proceeds = Decimal("0")
        spent = spent_by_group.get(group, Decimal("0"))
        if spent > 0:
            covered_proceeds = proceeds * covered_by_group.get(group, Decimal("0")) / spent
            excluded_by_group[group] = proceeds - covered_proceeds
            proceeds = covered_proceeds
        realized_acc += proceeds - cost_removed_by_group.get(group, Decimal("0"))

    def _latest_price(asset_key: str) -> Decimal | None:
        if preloaded_prices is not None:
            return preloaded_prices.get(asset_key)
        return get_crypto_info(session, asset_key, as_of=as_of, db_only=db_only)[1]

    negative_balances = []
    for asset_key, event in sorted(negative_by_asset.items(), key=lambda item: item[1]["since"]):
        price = _latest_price(asset_key)
        negative_balances.append(NegativeBalanceResponse(
            asset_key=asset_key,
            since=event["since"],
            shortfall=event["shortfall"],
            shortfall_value=round(event["shortfall"] * price, 2) if price else None,
            excluded_proceeds=round(sum((excluded_by_group.get(g, Decimal("0")) for g in event["groups"]), Decimal("0")), 2),
        ))

    if profit_loss_acc is not None:
        total_profit_loss_acc = profit_loss_acc + realized_acc
    else:
        total_profit_loss_acc = realized_acc

    return AccountSummaryResponse(
        total_invested=round(total_invested_acc, 2),
        total_deposits=round(total_deposits_acc, 2),
        total_withdrawals=round(total_withdrawals_acc, 2),
        total_fees=round(total_fees_acc, 2),
        total_gifts=round(gifts_acc, 2),
        currency="EUR",
        current_value=round(current_value_acc, 2) if current_value_acc is not None else None,
        cash_balance=round(cash_balance_acc, 2),
        profit_loss=round(profit_loss_acc, 2) if profit_loss_acc is not None else None,
        profit_loss_percentage=round(profit_loss_pct_acc, 2) if profit_loss_pct_acc is not None else None,
        realized_profit_loss=round(realized_acc, 2),
        total_profit_loss=round(total_profit_loss_acc, 2),
        negative_balances=negative_balances,
        positions=positions,
    )


# ── Balance helpers ──────────────────────────────────────────────────────────


def get_asset_key_balance(
    session: Session,
    account_uuid: str,
    asset_key: str,
    master_key: str,
    transactions: list[CryptoTransaction] | None = None,
) -> Decimal:
    """
    Compute the current net holding of *asset_key* in the given account.

    Credits (BUY, REWARD, DEPOSIT) add to the balance.
    Debits  (SPEND, TRANSFER, WITHDRAW, FEE)
    subtract from the balance.
    ANCHOR rows are skipped (accounting reference, not a real cash flow).

    If *transactions* is provided, it is used as-is instead of re-querying
    the database (caller already has the rows loaded).
    """
    if transactions is None:
        account_bidx = hash_index(account_uuid, master_key)
        transactions = session.exec(
            select(CryptoTransaction).where(CryptoTransaction.account_id_bidx == account_bidx)
        ).all()

    balance = Decimal("0")
    sym_upper = asset_key.upper()
    for tx in transactions:
        tx_sym = decrypt_data(tx.asset_key_enc, master_key).upper()
        if tx_sym != sym_upper:
            continue
        type_str = decrypt_data(tx.type_enc, master_key)
        amount = Decimal(decrypt_data(tx.amount_enc, master_key))
        if type_str in CryptoTransactionType.credit_types():
            balance += amount
        elif type_str in CryptoTransactionType.debit_types():
            balance -= amount
        # ANCHOR and unknown types: ignored

    return balance


def compute_balance_warning(
    session: Session,
    account_uuid: str,
    created_rows,
    master_key: str,
    extra_account_for_asset_keys: dict[str, str] | None = None,
) -> str | None:
    """
    Check whether any debited crypto asset key has gone negative after an operation.
    Returns a human-readable warning string (French) or None.

    extra_account_for_asset_keys maps asset_key → account_uuid to support
    cross-account checks (e.g. source account for a TRANSFER).
    """
    to_check: dict[str, str] = {}
    for row in created_rows:
        type_str = row.type if isinstance(row.type, str) else row.type.value
        if type_str not in CryptoTransactionType.debit_types():
            continue
        sym = (row.asset_key or "").upper()
        if not sym or sym in FIAT_ASSET_KEYS:
            continue
        acc = (
            extra_account_for_asset_keys.get(sym, account_uuid)
            if extra_account_for_asset_keys
            else account_uuid
        )
        to_check[sym] = acc

    if not to_check:
        return None

    txs_by_account: dict[str, list[CryptoTransaction]] = {}
    negative: list[str] = []
    for sym, acc in sorted(to_check.items()):
        if acc not in txs_by_account:
            account_bidx = hash_index(acc, master_key)
            txs_by_account[acc] = session.exec(
                select(CryptoTransaction).where(CryptoTransaction.account_id_bidx == account_bidx)
            ).all()
        balance = get_asset_key_balance(session, acc, sym, master_key, transactions=txs_by_account[acc])
        if balance < 0:
            negative.append(f"{sym} (solde\u00a0: {balance:+.8g})")

    if not negative:
        return None
    return "Solde insuffisant après cette opération\u00a0— " + ", ".join(negative)