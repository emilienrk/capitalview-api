"""Imported stock rows matched against stored ones (docs/stock-ledger.md D1 to D5, O1)."""

from datetime import datetime
from decimal import Decimal

import pytest
from sqlmodel import Session

from dtos.imports import ImportConfirmRequest, StockImportMatch
from dtos.stock import StockTransactionCreate
from models.enums import AssetType, StockTransactionType
from models.market import MarketAsset
from models.stock import StockAccount, StockTransaction
from services.encryption import encrypt_data, hash_index
from services.imports.registry import get_parser
from services.stock_transaction import create_eur_deposit, create_stock_transaction, get_account_transactions
from services.transaction_origin import ORIGIN_AUTO_PROVISION, ORIGIN_MANUAL, csv_origin

USER = "user-matching"
PEA = "pea-matching"
ISIN = "FR0011871110"
HEADER = "asset_key;type;amount;price_per_unit;fees;executed_at;notes\n"


@pytest.fixture(autouse=True)
def _account(session: Session, master_key: str):
    session.add(StockAccount(
        uuid=PEA,
        user_uuid_bidx=hash_index(USER, master_key),
        name_enc=encrypt_data("PEA", master_key),
        account_type_enc=encrypt_data("PEA", master_key),
    ))
    session.add(MarketAsset(asset_key=ISIN, symbol="PUST.PA", name="PUST", asset_type=AssetType.STOCK))
    session.commit()


def _typed_buy(session, master_key, at: datetime, quantity="4", price="97.24", origin=ORIGIN_MANUAL):
    return create_stock_transaction(session, StockTransactionCreate(
        account_id=PEA, asset_key=ISIN, type=StockTransactionType.BUY,
        amount=Decimal(quantity), price_per_unit=Decimal(price), fees=Decimal("0"), executed_at=at,
    ), master_key, origin=origin)


def _preview(session, master_key, lines: str):
    return get_parser("generic_stock").preview(session, HEADER + lines, {}, account_id=PEA, master_key=master_key)


def _confirm(session, master_key, preview, changes: dict | None = None):
    rows = [row.model_copy(update=(changes or {}).get(row.row_index, {})) for row in preview.stock_rows]
    request = ImportConfirmRequest(account_id=PEA, stock_rows=rows)
    return get_parser("generic_stock").execute(session, PEA, request, master_key)


def test_a_file_in_the_former_import_columns_needs_no_mapping(session: Session, master_key: str):
    parser = get_parser("generic_stock")
    csv = HEADER + "EUR;DEPOSIT;1000,00;;2,50;2026-11-06T09:00:00;VIR Virement depuis Compte courant\n"

    assert parser.detect(csv) > 0
    [row] = _preview(session, master_key, csv[len(HEADER):]).stock_rows
    assert (row.type, row.amount, row.fees) == ("DEPOSIT", 997.5, 0.0)
    assert row.notes == "VIR Virement depuis Compte courant"


def test_an_order_typed_by_hand_is_replaced_by_the_same_order_from_the_file(session: Session, master_key: str):
    typed = _typed_buy(session, master_key, datetime(2026, 11, 6, 16, 30), price="97.50")

    preview = _preview(session, master_key, f"{ISIN};BUY;4;97,24;0;2026-11-06T10:47:39;\n")
    [row] = preview.stock_rows
    assert (row.status, row.decision, row.match.id) == ("replaces_manual", "replace", typed.id)

    result = _confirm(session, master_key, preview)

    assert (result.imported_count, result.replaced_count) == (0, 1)
    stored = [tx for tx in get_account_transactions(session, PEA, master_key) if tx.type == "BUY"]
    assert [(tx.id, tx.price_per_unit, tx.origin) for tx in stored] == [(typed.id, Decimal("97.24"), csv_origin("generic_stock"))]


def test_the_same_quantity_two_days_apart_is_another_order(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2025, 4, 7, 10), quantity="5", price="22.09")

    [row] = _preview(session, master_key, f"{ISIN};BUY;5;22,2472;0;2025-04-09T10:00:00;\n").stock_rows

    assert row.status == "new"


def test_a_price_more_than_one_percent_away_is_another_order(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2025, 2, 24, 10), quantity="4", price="28.92")

    [row] = _preview(session, master_key, f"{ISIN};BUY;4;28,30;0;2025-02-24T15:00:00;\n").stock_rows

    assert row.status == "new"


def test_a_quantity_rounded_by_the_file_still_matches(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2026, 6, 12, 10), quantity="0.055378", price="116.76", origin=None)

    [row] = _preview(session, master_key, f"{ISIN};BUY;0,0554;116,76;0;2026-06-12T12:00:00;\n").stock_rows

    assert (row.status, row.decision) == ("probable_duplicate", "skip")


def test_a_row_imported_before_is_a_duplicate_and_skipped(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2026, 11, 6, 10, 47, 39), origin=csv_origin("generic_stock"))

    preview = _preview(session, master_key, f"{ISIN};BUY;4;97,24;0;2026-11-06T10:47:39;\n")
    assert (preview.stock_rows[0].status, preview.stock_rows[0].decision) == ("duplicate", "skip")

    result = _confirm(session, master_key, preview)
    assert (result.imported_count, result.skipped_duplicates) == (0, 1)


def test_two_identical_orders_facing_one_stored_are_ambiguous_and_one_is_kept(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2026, 11, 6, 10), origin=None)

    rows = _preview(session, master_key, f"{ISIN};BUY;4;97,24;0;2026-11-06T10:00:00;\n" * 2).stock_rows

    assert [r.status for r in rows] == ["ambiguous", "ambiguous"]
    assert sorted(r.decision for r in rows) == ["keep", "skip"]


def test_two_identical_orders_facing_two_stored_are_both_duplicates(session: Session, master_key: str):
    for _ in range(2):
        _typed_buy(session, master_key, datetime(2026, 11, 6, 10), origin=None)

    rows = _preview(session, master_key, f"{ISIN};BUY;4;97,24;0;2026-11-06T10:00:00;\n" * 2).stock_rows

    assert [r.status for r in rows] == ["duplicate", "duplicate"]


def test_keeping_both_imports_the_row_beside_the_stored_one(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2026, 11, 6, 16, 30))
    preview = _preview(session, master_key, f"{ISIN};BUY;4;97,24;0;2026-11-06T10:47:39;\n")

    result = _confirm(session, master_key, preview, {0: {"decision": "keep"}})

    assert result.imported_count == 1
    assert len([tx for tx in get_account_transactions(session, PEA, master_key) if tx.type == "BUY"]) == 2


def test_a_replacement_only_ever_targets_one_of_the_rows_own_look_alikes(session: Session, master_key: str):
    other = _typed_buy(session, master_key, datetime(2026, 1, 2, 10), quantity="1", price="80")
    preview = _preview(session, master_key, f"{ISIN};BUY;4;97,24;0;2026-11-06T10:47:39;\n")
    # A stored row it does not look like, sent as the one to replace.
    forged = StockImportMatch(id=other.id, executed_at="2026-01-02T10:00:00", amount=1, price_per_unit=80)

    result = _confirm(session, master_key, preview, {0: {"decision": "replace", "match": forged}})

    assert (result.imported_count, result.replaced_count) == (1, 0)
    assert session.get(StockTransaction, other.id) is not None


def test_imported_deposits_take_over_the_provisions_they_cover(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2026, 11, 6, 10, 47, 39))
    assert [tx.amount for tx in get_account_transactions(session, PEA, master_key) if tx.origin == ORIGIN_AUTO_PROVISION] == [
        Decimal("388.96")
    ]

    preview = _preview(session, master_key, "EUR;DEPOSIT;1000,00;;;2026-11-06T09:00:00;VIR\n")
    [change] = preview.stock_provisions
    assert (change.before, change.after) == (Decimal("388.96"), None)

    result = _confirm(session, master_key, preview)

    assert result.provisions_changed == 1
    assert not [tx for tx in get_account_transactions(session, PEA, master_key) if tx.origin == ORIGIN_AUTO_PROVISION]


def test_a_provision_is_never_matched_as_a_deposit(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2026, 11, 6, 10, 47, 39))

    [row] = _preview(session, master_key, "EUR;DEPOSIT;388,96;;;2026-11-06T09:00:00;\n").stock_rows

    assert row.status == "new"


def test_a_deposit_typed_in_the_form_is_marked_manual(session: Session, master_key: str):
    create_eur_deposit(session, PEA, Decimal("50"), datetime(2026, 1, 1), master_key, origin=ORIGIN_MANUAL)
    session.add(StockTransaction(
        account_id_bidx=hash_index(PEA, master_key),
        asset_key_enc=encrypt_data("EUR", master_key),
        type_enc=encrypt_data("DEPOSIT", master_key),
        amount_enc=encrypt_data("20", master_key),
        price_per_unit_enc=encrypt_data("1", master_key),
        fees_enc=encrypt_data("0", master_key),
        executed_at_enc=encrypt_data("2024-01-17T09:00:00", master_key),
    ))
    session.commit()

    origins = {tx.amount: tx.origin for tx in get_account_transactions(session, PEA, master_key)}
    assert origins == {Decimal("50"): ORIGIN_MANUAL, Decimal("20"): None}


def test_a_row_identical_in_every_written_field_says_so(session: Session, master_key: str):
    _typed_buy(session, master_key, datetime(2026, 11, 6, 10, 47, 39), origin=csv_origin("generic_stock"))

    same, other_fees = _preview(
        session, master_key,
        f"{ISIN};BUY;4;97,24;0;2026-11-06T10:47:39;\n{ISIN};BUY;4;97,24;1,5;2026-11-06T10:47:39;\n",
    ).stock_rows

    assert same.match.identical is True
    assert other_fees.match.identical is False
