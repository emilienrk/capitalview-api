"""Automatic provisions derived from an account's real rows (docs/stock-ledger.md P1 to P4)."""

from datetime import datetime
from decimal import Decimal

import pytest
from sqlmodel import Session, select

from dtos.stock import StockTransactionCreate, StockTransactionUpdate
from models.enums import AssetType, StockTransactionType
from models.market import MarketAsset
from models.stock import StockAccount, StockTransaction
from services.encryption import encrypt_data, hash_index
from services.stock_provisions import ProvisionIsDerived, simulate_provisions
from services.stock_transaction import (
    create_eur_deposit,
    create_stock_transaction,
    delete_stock_transaction,
    get_account_transactions,
    update_stock_transaction,
)
from services.transaction_origin import ORIGIN_AUTO_PROVISION, ORIGIN_MANUAL

USER = "user-provisions"
PEA = "pea-provisions"
ISIN = "FR0013412020"


@pytest.fixture(autouse=True)
def _account(session: Session, master_key: str):
    session.add(StockAccount(
        uuid=PEA,
        user_uuid_bidx=hash_index(USER, master_key),
        name_enc=encrypt_data("PEA", master_key),
        account_type_enc=encrypt_data("PEA", master_key),
    ))
    session.add(MarketAsset(asset_key=ISIN, symbol="PAEEM.PA", name="PAEEM", asset_type=AssetType.STOCK))
    session.commit()


def _buy(session, master_key, at: datetime, quantity="15", price="33.115"):
    return create_stock_transaction(session, StockTransactionCreate(
        account_id=PEA, asset_key=ISIN, type=StockTransactionType.BUY,
        amount=Decimal(quantity), price_per_unit=Decimal(price), fees=Decimal("0"), executed_at=at,
    ), master_key, origin=ORIGIN_MANUAL)


def _deposit(session, master_key, at: datetime, amount: str):
    return create_eur_deposit(session, PEA, Decimal(amount), at, master_key, origin=ORIGIN_MANUAL)


def _provisions(session, master_key):
    return [tx for tx in get_account_transactions(session, PEA, master_key) if tx.origin == ORIGIN_AUTO_PROVISION]


def test_a_buy_short_of_cash_is_provisioned_for_what_it_lacks(session: Session, master_key: str):
    _deposit(session, master_key, datetime(2026, 11, 5, 9), "100")
    _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))

    [provision] = _provisions(session, master_key)
    assert provision.amount == Decimal("396.72")
    assert provision.executed_at == datetime(2026, 11, 6, 10, 49, 10)
    assert provision.notes == "Provision automatique"


def test_a_deposit_imported_after_the_buy_it_preceded_takes_over_the_provision(session: Session, master_key: str):
    _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))
    assert len(_provisions(session, master_key)) == 1

    _deposit(session, master_key, datetime(2026, 11, 6, 9), "1000")

    assert _provisions(session, master_key) == []


def test_a_deposit_booked_within_seven_days_after_the_buy_takes_over_its_provision(session: Session, master_key: str):
    _buy(session, master_key, datetime(2026, 11, 12, 16, 7, 50))
    _deposit(session, master_key, datetime(2026, 11, 19, 9), "1000")

    assert _provisions(session, master_key) == []


def test_a_deposit_booked_more_than_seven_days_after_the_buy_leaves_the_provision(session: Session, master_key: str):
    _buy(session, master_key, datetime(2026, 11, 12, 16, 7, 50))
    _deposit(session, master_key, datetime(2026, 11, 20, 9), "1000")

    assert [p.amount for p in _provisions(session, master_key)] == [Decimal("496.72")]


def test_a_deposit_smaller_than_the_provision_shrinks_it(session: Session, master_key: str):
    _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))
    _deposit(session, master_key, datetime(2026, 11, 6, 9), "300")

    assert [p.amount for p in _provisions(session, master_key)] == [Decimal("196.72")]


def test_deleting_a_buy_takes_its_provision_along(session: Session, master_key: str):
    buy = _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))
    delete_stock_transaction(session, buy.id, USER, master_key)

    assert _provisions(session, master_key) == []


def test_editing_a_buy_resizes_its_provision(session: Session, master_key: str):
    buy = _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))
    row = session.get(StockTransaction, buy.id)
    update_stock_transaction(session, row, StockTransactionUpdate(amount=Decimal("10")), USER, master_key)

    assert [p.amount for p in _provisions(session, master_key)] == [Decimal("331.15")]


def test_a_provision_cannot_be_edited_or_deleted_by_hand(session: Session, master_key: str):
    _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))
    [provision] = _provisions(session, master_key)

    with pytest.raises(ProvisionIsDerived):
        delete_stock_transaction(session, provision.id, USER, master_key)
    with pytest.raises(ProvisionIsDerived):
        update_stock_transaction(
            session, session.get(StockTransaction, provision.id), StockTransactionUpdate(amount=Decimal("1")), USER, master_key
        )


def test_a_provision_stored_before_the_flag_is_recognised_by_its_note(session: Session, master_key: str):
    session.add(StockTransaction(
        account_id_bidx=hash_index(PEA, master_key),
        asset_key_enc=encrypt_data("EUR", master_key),
        type_enc=encrypt_data("DEPOSIT", master_key),
        amount_enc=encrypt_data("496.72", master_key),
        price_per_unit_enc=encrypt_data("1", master_key),
        fees_enc=encrypt_data("0", master_key),
        executed_at_enc=encrypt_data("2026-11-06T10:49:10", master_key),
        notes_enc=encrypt_data("Provision automatique", master_key),
    ))
    session.commit()
    _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))

    rows = session.exec(select(StockTransaction).where(StockTransaction.is_auto_provision)).all()
    assert len(rows) == 1
    assert [p.amount for p in _provisions(session, master_key)] == [Decimal("496.72")]


def test_simulating_an_import_writes_nothing(session: Session, master_key: str):
    _buy(session, master_key, datetime(2026, 11, 6, 10, 49, 11))

    class Deposit:
        type, asset_key = "DEPOSIT", "EUR"
        amount, price_per_unit, fees = Decimal("1000"), Decimal("1"), Decimal("0")
        executed_at = datetime(2026, 11, 6, 9)

    [change] = simulate_provisions(session, hash_index(PEA, master_key), master_key, [Deposit()], set())

    assert (change.before, change.after) == (Decimal("496.72"), None)
    assert len(_provisions(session, master_key)) == 1
