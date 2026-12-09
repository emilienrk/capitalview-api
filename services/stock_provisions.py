"""Automatic cash provisions of a stock account, derived from its real rows.

Rules: docs/stock-ledger.md — P1 to P4. A provision is never typed: it is what
a BUY lacked in cash once the account is replayed without any provision. So
every write to an account recomputes them, and a real deposit, typed or
imported, takes over the provisions it covers instead of adding to them.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlmodel import Session, select

from models.stock import StockTransaction
from services.analytics.flows import AUTO_PROVISION_NOTE
from services.encryption import encrypt_data
from services.transaction_origin import ORIGIN_AUTO_PROVISION, encrypt_origin

# A deposit booked up to this long after the BUY it funds is a date offset:
# a PEA cannot buy without cash (P3).
PROVISION_WINDOW = timedelta(days=7)

# A provision is dated just before its BUY so that it is replayed first.
_LEAD = timedelta(seconds=1)

# Replay order within one timestamp: cash in first, then inventory changes
# (the order bulk_create_stock_transactions replays an import in).
_TYPE_ORDER = {"DEPOSIT": 0, "GIFT": 0, "DIVIDEND": 1, "BUY": 2, "SELL": 3}


class ProvisionIsDerived(ValueError):
    """A provision is recomputed from the real rows: editing or deleting it by
    hand would be undone at the next write."""

    def __init__(self) -> None:
        super().__init__(
            "Provision automatique : elle se recalcule à chaque écriture sur le compte et disparaît "
            "d'elle-même quand un dépôt réel couvre l'achat. Ajoutez plutôt le dépôt."
        )


@dataclass(frozen=True)
class NeededProvision:
    executed_at: datetime
    amount: Decimal
    # Real deposits booked after the BUY and pulled back to it (P3).
    absorbed: tuple[datetime, ...] = ()


@dataclass(frozen=True)
class ProvisionChange:
    executed_at: datetime
    before: Decimal | None  # None: the provision is new
    after: Decimal | None  # None: the provision goes
    absorbed_by: tuple[datetime, ...] = ()


def cash_effect(tx) -> Decimal:
    """What a row does to the account's euros."""
    is_cash = tx.asset_key == "EUR"
    if tx.type == "DEPOSIT" and is_cash:
        return tx.amount - tx.fees
    if tx.type == "BUY" and not is_cash:
        return -(tx.amount * tx.price_per_unit + tx.fees)
    if tx.type in ("DIVIDEND", "GIFT") or (tx.type == "SELL" and not is_cash):
        return tx.amount * tx.price_per_unit - tx.fees
    if tx.type == "WITHDRAW" and is_cash:
        return -(tx.amount + tx.fees)
    return Decimal("0")


def is_provision(row: StockTransaction, tx) -> bool:
    """Flagged, or written before the flag existed (P1)."""
    if row.is_auto_provision:
        return True
    return tx.type == "DEPOSIT" and tx.asset_key == "EUR" and (tx.notes or "").strip() == AUTO_PROVISION_NOTE


def plan_provisions(real_rows: list) -> list[NeededProvision]:
    """The provisions an account needs, from its real rows alone (P2, P3).

    Replayed in order; a BUY short of cash first pulls back the real deposits
    booked within PROVISION_WINDOW after it, and is provisioned for the rest.
    """
    rows = sorted(
        enumerate(real_rows), key=lambda item: (item[1].executed_at, _TYPE_ORDER.get(item[1].type, 99), item[0])
    )
    ordered = [tx for _, tx in rows]
    unspent = {id(tx): cash_effect(tx) for tx in ordered if tx.type == "DEPOSIT" and tx.asset_key == "EUR"}

    cash = Decimal("0")
    needed: list[NeededProvision] = []
    for i, tx in enumerate(ordered):
        if id(tx) in unspent:
            cash += unspent[id(tx)]
            unspent[id(tx)] = Decimal("0")
            continue
        if tx.type == "BUY" and tx.asset_key != "EUR":
            cost = -cash_effect(tx)
            short = cost - max(cash, Decimal("0"))
            absorbed: list[datetime] = []
            if short > 0:
                for later in ordered[i + 1:]:
                    if later.executed_at > tx.executed_at + PROVISION_WINDOW:
                        break
                    left = unspent.get(id(later), Decimal("0"))
                    if left <= 0 or later.executed_at <= tx.executed_at:
                        continue
                    taken = min(left, short)
                    unspent[id(later)] = left - taken
                    cash += taken
                    short -= taken
                    absorbed.append(later.executed_at)
                    if short <= 0:
                        break
            if short > 0:
                amount = round(short, 2)
                needed.append(NeededProvision(tx.executed_at - _LEAD, amount, tuple(absorbed)))
                cash += amount
        cash += cash_effect(tx)
    return needed


def _match(existing: list[tuple[StockTransaction, object]], needed: list[NeededProvision]):
    """Pair stored provisions with needed ones, by date: an equal amount first,
    then any. Returns (kept, updated, created, deleted)."""
    stored_at: dict[datetime, list] = defaultdict(list)
    for row, tx in existing:
        stored_at[tx.executed_at].append((row, tx))
    needed_at: dict[datetime, list[NeededProvision]] = defaultdict(list)
    for need in needed:
        needed_at[need.executed_at].append(need)

    kept, updated, created, deleted = [], [], [], []
    for at in sorted(set(stored_at) | set(needed_at)):
        stored = list(stored_at.get(at, []))
        wanted = list(needed_at.get(at, []))
        for need in list(wanted):
            same = next((pair for pair in stored if pair[1].amount == need.amount), None)
            if same is not None:
                stored.remove(same)
                wanted.remove(need)
                kept.append((same, need))
        for pair, need in zip(stored, wanted):
            updated.append((pair, need))
        created.extend(wanted[len(stored):])
        deleted.extend(stored[len(wanted):])
    return kept, updated, created, deleted


def _changes(kept, updated, created, deleted) -> list[ProvisionChange]:
    changes = [
        ProvisionChange(tx.executed_at, tx.amount, need.amount, need.absorbed) for (_, tx), need in updated
    ]
    changes += [ProvisionChange(need.executed_at, None, need.amount, need.absorbed) for need in created]
    changes += [ProvisionChange(tx.executed_at, tx.amount, None) for _, tx in deleted]
    return sorted(changes, key=lambda change: change.executed_at)


def read_account(session: Session, account_bidx: str, master_key: str):
    """The account's real rows and its provisions, each as (row, decrypted)."""
    from services.stock_transaction import _decrypt_transaction

    rows = session.exec(select(StockTransaction).where(StockTransaction.account_id_bidx == account_bidx)).all()
    real, provisions = [], []
    for row in sorted(rows, key=lambda r: r.created_at or datetime.min):
        tx = _decrypt_transaction(row, master_key)
        if is_provision(row, tx):
            provisions.append((row, tx))
        else:
            real.append((row, tx))
    return real, provisions


def simulate_provisions(
    session: Session,
    account_bidx: str,
    master_key: str,
    incoming: list,
    removed_ids: set[str],
) -> list[ProvisionChange]:
    """What reconcile_provisions would change once `incoming` rows are written
    and the rows of `removed_ids` deleted. Writes nothing."""
    real, provisions = read_account(session, account_bidx, master_key)
    kept_real = [tx for row, tx in real if row.uuid not in removed_ids]
    return _changes(*_match(provisions, plan_provisions(kept_real + list(incoming))))


def reconcile_provisions(session: Session, account_bidx: str, master_key: str) -> list[ProvisionChange]:
    """Bring the account's provisions in line with its real rows, and say what
    changed."""
    real, provisions = read_account(session, account_bidx, master_key)
    kept, updated, created, deleted = _match(provisions, plan_provisions([tx for _, tx in real]))

    for (row, _), need in updated:
        row.amount_enc = encrypt_data(str(need.amount), master_key)
        _mark(row, master_key)
        session.add(row)
    for (row, _), _need in kept:
        if not row.is_auto_provision or not row.origin_enc:
            _mark(row, master_key)
            session.add(row)
    for need in created:
        row = StockTransaction(
            account_id_bidx=account_bidx,
            asset_key_enc=encrypt_data("EUR", master_key),
            type_enc=encrypt_data("DEPOSIT", master_key),
            amount_enc=encrypt_data(str(need.amount), master_key),
            price_per_unit_enc=encrypt_data("1", master_key),
            fees_enc=encrypt_data("0", master_key),
            executed_at_enc=encrypt_data(need.executed_at.isoformat(), master_key),
            notes_enc=encrypt_data(AUTO_PROVISION_NOTE, master_key),
        )
        _mark(row, master_key)
        session.add(row)
    for row, _ in deleted:
        session.delete(row)
    session.commit()
    return _changes(kept, updated, created, deleted)


def _mark(row: StockTransaction, master_key: str) -> None:
    row.is_auto_provision = True
    row.origin_enc = encrypt_origin(ORIGIN_AUTO_PROVISION, master_key)


def history_floor(days: list[date | None]) -> list[date]:
    """The days whose history a write on them may change: a deposit takes over
    provisions dated up to PROVISION_WINDOW before it (P3)."""
    return [day - PROVISION_WINDOW for day in days if day is not None]
