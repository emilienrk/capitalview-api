"""
Recurring payments and income in the rebuild of the transfer patterns
(services/banking/recurring_series.py) and what the readers make of them.

Labels are shaped like the real ones, names replaced.
"""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlmodel import Session, select

from dtos.banking import (
    BankContributionDecisionKind,
    BankTransferDecisionKind,
    BankTypeRuleWrite,
    RecurringDecisionKind,
    RecurringDirection,
    RecurringNature,
    RecurringState,
    RuleMatch,
    TypeScope,
    TypeSource,
)
from dtos.banking import CashflowType as Type
from models.banking import BankAccountLink
from services.banking.contribution_decisions import record_contribution_decision
from services.banking.flows import (
    list_flow_group,
    list_month_transactions,
    preview_rule,
    review_queue,
    set_transaction_type,
    transfer_patterns,
)
from services.banking.history import action_history, undo_action
from services.banking.ledger import build_ledger
from services.banking.real_cashflow import (
    real_cashflow_current,
    real_cashflow_month,
    real_cashflow_year,
)
from services.banking.recurring import (
    DirectionMismatchError,
    NatureMismatchError,
    decide,
    list_recurring,
    merge,
    update,
)
from services.banking.transfer_decisions import record_decision
from services.encryption import hash_index
from tests.services.test_banking_contributions import _deposit, _pea
from tests.services.test_banking_flows import USER, _raw, _store
from tests.services.test_banking_real_cashflow import CURRENT, LIVRET, TODAY, _ops

NEOBANK = "neobank"


def _months(account: str, first: str, count: int, day: int, amount, label: str, direction: str = "DBIT"):
    """One operation a month from `first` ("YYYY-MM"), `amount` a string or a
    function of the month's rank."""
    year, month = int(first[:4]), int(first[5:])
    operations = []
    for k in range(count):
        index = year * 12 + month - 1 + k
        operations.append((
            account, f"{index // 12:04d}-{index % 12 + 1:02d}-{day:02d}",
            amount(k) if callable(amount) else amount, direction, label,
        ))
    return operations


def _recurring(session: Session, master_key: str):
    return transfer_patterns(session, USER, master_key).recurring


def _confirm_all(session: Session, master_key: str) -> None:
    """What the user does before any series found counts: confirm it."""
    for stored in _recurring(session, master_key):
        if stored.decision is None:
            decide(session, USER, master_key, stored.carrier, RecurringDecisionKind.CONFIRM)


def test_a_monthly_direct_debit_is_offered_and_counts_once_confirmed(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2025-06", 8, 5, "39.00", "PRLV SEPA BASIC FIT"))

    [stored] = _recurring(session, master_key)
    assert (stored.state, stored.cadence, stored.counted, stored.question) == ("candidate", "monthly", False, True)
    assert len(stored.members) == 8
    assert transfer_patterns(session, USER, master_key).recurring_questions == {"2026-01": 1}

    _confirm_all(session, master_key)
    [stored] = _recurring(session, master_key)
    assert (stored.state, stored.counted, stored.question) == ("confirmed", True, False)
    assert transfer_patterns(session, USER, master_key).recurring_questions == {}


def test_three_card_payments_of_one_amount_are_offered(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2026-01", 3, 2, "21.60", "CARTE ANTHROPIC* CLAUDE CB*0837"))

    [stored] = _recurring(session, master_key)
    assert (stored.state, stored.counted, stored.question) == ("candidate", False, True)


def test_a_payment_whose_amount_moves_is_offered_from_its_fourth(session: Session, master_key: str):
    moving = _months(CURRENT, "2026-01", 4, 2, lambda k: f"{7 + k}.79", "CARTE OVH SAS CB*0837")
    _ops(session, master_key, *moving[:3])
    assert _recurring(session, master_key) == []

    _ops(session, master_key, moving[3])
    [stored] = _recurring(session, master_key)
    assert (stored.state, stored.variable, stored.counted, stored.question) == ("candidate", True, False, True)


def test_three_transfers_ask_on_the_last_one(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2026-01", 3, 2, "21.60", POCKET_MONEY))

    [stored] = _recurring(session, master_key)
    assert (stored.state, stored.counted) == ("candidate", False)
    assert stored.question
    march = {tx.operation_date: tx for tx in list_month_transactions(session, USER, master_key, "2026-03").transactions}
    assert stored.carrier == march[date(2026, 3, 2)].id
    assert transfer_patterns(session, USER, master_key).recurring_questions == {"2026-03": 1}


def test_rent_by_transfer_is_asked_as_recurring_only(session: Session, master_key: str):
    """One place at a time: « Récurrents » asks, « À trier » waits for a
    refusal — the rent being past the threshold a debit asks from."""
    _ops(session, master_key, *_months(CURRENT, "2026-01", 4, 3, "530.00", "VIR SEPA TRANSALP'DOME S.A.S."))

    [stored] = _recurring(session, master_key)
    assert stored.state == "candidate" and stored.question
    assert transfer_patterns(session, USER, master_key).recurring_questions == {"2026-04": 1}
    assert all(q.kind.value == "recurring" for q in review_queue(session, USER, master_key).questions)
    rows = list_month_transactions(session, USER, master_key, "2026-04").transactions
    assert [(tx.type_source, tx.flow_question) for tx in rows] == [(TypeSource.RECURRING, None)]

    decide(session, USER, master_key, stored.carrier, RecurringDecisionKind.REFUSE)

    flows = [q for q in review_queue(session, USER, master_key).questions if q.kind.value == "flow"]
    assert [q.operation_count for q in flows] == [4]


def test_rent_the_user_typed_neutral_is_not_offered(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2026-01", 4, 3, "380.00", "VIR SEPA Frederic Durand"))
    last = list_month_transactions(session, USER, master_key, "2026-04").transactions[0]
    set_transaction_type(session, USER, master_key, last.id, Type.NEUTRAL, TypeScope.LABEL)

    assert _recurring(session, master_key) == []


def test_an_internal_transfer_is_never_a_member(session: Session, master_key: str):
    # One month's rent meets a credit of its amount on the savings account the
    # same day: a pair by law, so that month is not the rent's.
    _ops(
        session, master_key,
        *_months(CURRENT, "2026-01", 5, 3, "530.00", "VIR SEPA TRANSALP'DOME S.A.S."),
        (LIVRET, "2026-03-03", "530.00", "CRDT", "VIR SEPA DEPUIS COMPTE COURANT"),
    )
    last = list_month_transactions(session, USER, master_key, "2026-05").transactions[0]
    set_transaction_type(session, USER, master_key, last.id, Type.EXPENSE, TypeScope.LABEL)
    paired = {tx.id for tx in list_month_transactions(session, USER, master_key, "2026-03").transactions}

    [stored] = _recurring(session, master_key)
    assert len(stored.members) == 4
    assert not paired & {member.uuid for member in stored.members}


def test_the_rebuild_is_the_same_twice(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "39.00", "PRLV SEPA BASIC FIT"),
        *_months(CURRENT, "2026-01", 3, 2, "21.60", "CARTE ANTHROPIC* CLAUDE CB*0837"),
        *_months(NEOBANK, "2025-01", 6, 12, lambda k: f"{10 + k}.40", "CARTE LIDL"),
    )
    first = [s.to_json() for s in transfer_patterns(session, USER, master_key, rebuild=True).recurring]
    second = [s.to_json() for s in transfer_patterns(session, USER, master_key, rebuild=True).recurring]
    assert first == second and first


# ---------------------------------------------------------------------------
# What the readers make of them
# ---------------------------------------------------------------------------

BASIC_FIT = "PRLV SEPA BASIC FIT"
# A transfer to a person: rent, pocket money or savings elsewhere.
POCKET_MONEY = "VIR SEPA MARIE DUPONT"
EDF = "PRLV SEPA EDF clients particuliers"
EDF_NAME = "EDF clients particuliers"


def _synced(session: Session, master_key: str, account: str, day: date) -> None:
    """The account's last sync: a recurring payment on an account synced long ago
    reads as stale, whatever it last debited."""
    link = session.exec(select(BankAccountLink).where(
        BankAccountLink.bank_account_uuid_bidx == hash_index(account, master_key)
    )).one()
    link.last_synced_at = day
    session.add(link)
    session.commit()


def _month_items(session: Session, master_key: str, period: str) -> list:
    return list_month_transactions(session, USER, master_key, period).transactions


def _bounced(session: Session, master_key: str, period: str) -> None:
    """Bind the month's debit to the credit that took it back."""
    month = {tx.is_credit: tx for tx in _month_items(session, master_key, period)}
    record_decision(session, USER, master_key, month[False].id, month[True].id, BankTransferDecisionKind.REVERSAL)


def test_a_member_carries_its_recurring_payment_and_a_cancelled_one_counts_for_nothing(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "39.00", BASIC_FIT),
        # October's debit bounced.
        (CURRENT, "2025-10-09", "39.00", "CRDT", "REJ PRLV SEPA BASIC FIT"),
    )
    _bounced(session, master_key, "2025-10")
    _confirm_all(session, master_key)
    [september] = _month_items(session, master_key, "2025-09")
    tag = september.recurring
    assert (tag.state, tag.role, tag.cadence) == ("confirmed", "regular", "monthly")
    october = {tx.is_credit: tx for tx in _month_items(session, master_key, "2025-10")}
    assert october[False].recurring.role == "cancelled"

    ledger = build_ledger(session, USER, master_key)
    rows = {row.id: row for row in ledger.rows}
    assert ledger.recurring[rows[september.id].recurring].key == tag.key
    assert rows[october[False].id].recurring is None


def test_the_question_sits_on_the_last_debit_alone_and_is_left_to_its_tab(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2026-01", 3, 2, "21.60", POCKET_MONEY))
    [february] = _month_items(session, master_key, "2026-02")
    [march] = _month_items(session, master_key, "2026-03")
    assert february.recurring_question is None and february.recurring is None
    question = march.recurring_question
    assert (question.cadence, question.amount, question.occurrence_count, question.since) == (
        "monthly", Decimal("21.60"), 3, date(2026, 1, 2),
    )
    assert question.annual_estimate == Decimal("259.20")
    assert list_month_transactions(session, USER, master_key, "2026-03").transfer_questions == 0
    rows = {row.id: row for row in build_ledger(session, USER, master_key).rows}
    assert (rows[march.id].question, rows[february.id].question) == ("recurring", None)


def test_the_queue_leaves_a_recurring_payment_to_its_tab_and_only_counts_it(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2026-01", 3, 2, "21.60", POCKET_MONEY),
        (CURRENT, "2026-02-10", "500.00", "CRDT", "VIR SEPA JEAN TIERS"),
        (CURRENT, "2026-02-12", "150.00", "CRDT", "VIR SEPA PAUL AUTRE"),
    )
    queue = review_queue(session, USER, master_key)
    assert [(q.kind, q.amount) for q in queue.questions] == [("flow", Decimal("500.00")), ("flow", Decimal("150.00"))]
    assert (queue.total_amount, queue.total_count, queue.recurring_count) == (Decimal("650.00"), 2, 1)
    assert [(y.year, y.amount, y.count) for y in queue.years] == [(2026, Decimal("650.00"), 2)]


def test_a_refund_from_a_counted_recurring_payment_comes_off_its_spending_unasked(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
        (CURRENT, "2026-02-20", "144.15", "CRDT", "VIR SEPA EDF clients particuliers REGULARISATION"),
    )
    _confirm_all(session, master_key)
    [refund] = [tx for tx in _month_items(session, master_key, "2026-02") if tx.is_credit]
    assert refund.recurring.role == "refund"
    assert (refund.cashflow_type, refund.type_source, refund.flow_question) == (Type.EXPENSE, TypeSource.RECURRING, None)
    assert review_queue(session, USER, master_key).questions == []


def test_a_payment_made_by_transfer_takes_its_refund_once_confirmed(session: Session, master_key: str):
    """No means of payment is read: a rent's regularisation is its refund, as
    any payment's, once the user confirmed it."""
    rent = "VIR SEPA TRANSALP'DOME S.A.S."
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 3, "530.00", rent),
        (CURRENT, "2026-02-20", "150.00", "CRDT", "VIR SEPA TRANSALP'DOME S.A.S. REGULARISATION"),
    )
    [stored] = _recurring(session, master_key)
    decide(session, USER, master_key, stored.carrier, RecurringDecisionKind.CONFIRM)

    [credit] = [tx for tx in _month_items(session, master_key, "2026-02") if tx.is_credit]
    assert credit.recurring.role == "refund"
    assert (credit.cashflow_type, credit.type_source, credit.flow_question) == (Type.EXPENSE, TypeSource.RECURRING, None)


def test_recurring_payments_are_part_of_the_expenses_month_by_month_as_the_ledger_adds_them(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
        (CURRENT, "2025-10-09", "60.00", "CRDT", "REJ PRLV SEPA EDF clients particuliers"),
        (CURRENT, "2026-01-20", "44.15", "CRDT", "VIR SEPA EDF clients particuliers REGULARISATION"),
        # A refund nobody answered for: it comes off all the same.
        (CURRENT, "2025-12-15", "39.26", "CRDT", "VIR SEPA EDF clients particuliers"),
        *_months(CURRENT, "2025-06", 8, 12, lambda k: f"{30 + 7 * k}.10", "CARTE CARREFOUR ANNECY CB*0837"),
    )
    _bounced(session, master_key, "2025-10")
    # The shopping is offered too: only EDF is confirmed.
    edf = next(stored for stored in _recurring(session, master_key) if stored.amount == Decimal("60.00"))
    decide(session, USER, master_key, edf.carrier, RecurringDecisionKind.CONFIRM)
    refund = next(tx for tx in _month_items(session, master_key, "2026-01") if tx.is_credit)
    set_transaction_type(session, USER, master_key, refund.id, Type.EXPENSE, TypeScope.OPERATION)

    year = real_cashflow_year(session, USER, master_key, 2025, today=TODAY)
    months = {m.period: m for m in year.months}
    # Paid, bounced and refunded: October counts nothing, January less the refund.
    assert months["2025-09"].recurring == Decimal("60.00")
    assert months["2025-10"].recurring == Decimal("0")
    assert months["2025-12"].recurring == Decimal("20.74")
    assert real_cashflow_month(session, USER, master_key, "2026-01", today=TODAY).totals.recurring == Decimal("15.85")
    assert all(m.recurring <= m.expenses for m in year.months)

    ledger = build_ledger(session, USER, master_key)
    by_month: dict[str, Decimal] = {}
    for row in ledger.rows:
        if row.recurring is not None:
            assert row.counted
            by_month[f"{row.day:%Y-%m}"] = by_month.get(f"{row.day:%Y-%m}", Decimal("0")) + row.signed
    assert {p: m.recurring for p, m in months.items() if m.recurring} == {
        p: amount for p, amount in by_month.items() if p.startswith("2025") and amount
    }


def test_the_month_says_what_each_recurring_payment_is_filed_as(session: Session, master_key: str):
    # Nothing is guessed: a payment carries a nature only once the user files it.
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
        *_months(CURRENT, "2025-06", 8, 12, "39.00", BASIC_FIT),
    )
    _confirm_all(session, master_key)
    edf = next(i for i in list_recurring(session, USER, master_key, today=TODAY).items if i.amount == Decimal("60.00"))
    assert edf.nature is None
    update(session, USER, master_key, edf.id, {"nature": RecurringNature.ENERGY})

    detail = real_cashflow_month(session, USER, master_key, "2025-09", today=TODAY)
    assert {item.name: item.nature for item in detail.recurring} == {EDF_NAME: RecurringNature.ENERGY, "Basic Fit": None}
    # Filing one moves no total: it says what the spending is, not how it counts.
    year = real_cashflow_year(session, USER, master_key, 2025, today=TODAY)
    assert {m.period: m.recurring for m in year.months}["2025-09"] == Decimal("99.00")
    assert all(m.recurring <= m.expenses for m in year.months)


def test_the_month_lists_what_each_recurring_payment_weighed(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
        *_months(CURRENT, "2025-06", 8, 10, "39.00", BASIC_FIT),
    )
    _confirm_all(session, master_key)
    detail = real_cashflow_month(session, USER, master_key, "2025-12", today=TODAY)
    assert [(s.name, s.amount, s.count) for s in detail.recurring] == [
        ("EDF clients particuliers", Decimal("60.00"), 1), ("Basic Fit", Decimal("39.00"), 1),
    ]
    assert detail.totals.recurring == Decimal("99.00")


def test_what_is_fixed_and_what_is_still_due_this_month(session: Session, master_key: str):
    today = date(2026, 4, 9)
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF),
        *_months(CURRENT, "2025-08", 8, 10, "39.00", BASIC_FIT),
        # Ended long ago: neither fixed nor due.
        *_months(CURRENT, "2024-01", 8, 15, "9.99", "PRLV SEPA DEEZER"),
    )
    # Not booked yet: the fifth of April's debit, still expected; the tenth's
    # already on its way.
    _store(session, master_key, CURRENT, _raw("39.00", "DBIT", "2026-04-08", ref="pending-fit", status="PDNG", label=BASIC_FIT))
    _synced(session, master_key, CURRENT, today)
    _confirm_all(session, master_key)

    assert real_cashflow_year(session, USER, master_key, 2026, today=today).running_recurring == Decimal("99.00")
    current = real_cashflow_current(session, USER, master_key, today=today)
    assert [(due.name, due.date, due.amount) for due in current.upcoming] == [
        ("EDF clients particuliers", date(2026, 4, 5), Decimal("60.00")),
    ]
    assert current.upcoming_amount == Decimal("60.00")


def test_an_account_not_synced_since_keeps_its_fixed_charges_but_expects_nothing(session: Session, master_key: str):
    # Confirmed on an account last synced before its due date: still fixed,
    # in the Réel as in the Récurrents tab — but no due date is expected of
    # it this month, since one may have passed unseen.
    today = date(2026, 4, 2)
    _ops(session, master_key, *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF))
    _synced(session, master_key, CURRENT, date(2026, 3, 20))
    _confirm_all(session, master_key)

    listed = list_recurring(session, USER, master_key, today=today)
    assert (listed.items[0].status, listed.monthly_total) == ("stale", Decimal("60.00"))
    assert real_cashflow_year(session, USER, master_key, 2026, today=today).running_recurring == Decimal("60.00")
    assert real_cashflow_current(session, USER, master_key, today=today).upcoming == []


def _confirmed_edf(session: Session, master_key: str, today: date) -> list:
    _ops(session, master_key, *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF))
    _synced(session, master_key, CURRENT, today)
    _confirm_all(session, master_key)
    return list_month_transactions(session, USER, master_key, "2026-03").transactions


def test_a_rule_typing_a_confirmed_recurring_otherwise_takes_it_out_of_what_is_fixed(
    session: Session, master_key: str,
):
    # Confirmed, then its label ruled as not counted: the cash flow already left
    # its operations out; what is fixed and what is due follow.
    today = date(2026, 4, 2)
    [last] = _confirmed_edf(session, master_key, today)
    set_transaction_type(session, USER, master_key, last.id, Type.NEUTRAL, TypeScope.LABEL)

    [ruled] = list_month_transactions(session, USER, master_key, "2026-03").transactions
    listed = list_recurring(session, USER, master_key, today=today)
    [item] = listed.items
    assert (item.state, item.retyped.type, item.retyped.rule_id) == (
        RecurringState.CONFIRMED, Type.NEUTRAL, ruled.type_rule_id,
    )
    assert listed.monthly_total == Decimal("0") and item.paid_total == Decimal("480.00")
    assert real_cashflow_year(session, USER, master_key, 2026, today=today).running_recurring == Decimal("0")
    assert real_cashflow_current(session, USER, master_key, today=today).upcoming == []

    # The rule withdrawn, it is fixed again.
    set_transaction_type(session, USER, master_key, last.id, Type.EXPENSE, TypeScope.LABEL)
    listed = list_recurring(session, USER, master_key, today=today)
    assert (listed.items[0].retyped, listed.monthly_total) == (None, Decimal("60.00"))


def test_a_choice_by_hand_on_its_latest_payment_leaves_it_fixed(session: Session, master_key: str):
    # One operation, not the ones to come: the next one counts again.
    today = date(2026, 4, 2)
    [last] = _confirmed_edf(session, master_key, today)
    set_transaction_type(session, USER, master_key, last.id, Type.NEUTRAL, TypeScope.OPERATION)

    listed = list_recurring(session, USER, master_key, today=today)
    assert (listed.items[0].retyped, listed.monthly_total) == (None, Decimal("60.00"))


def test_the_preview_of_a_rule_names_the_recurring_it_would_take_out(session: Session, master_key: str):
    _confirmed_edf(session, master_key, date(2026, 4, 2))

    def preview(kind: Type) -> list[str]:
        rule = BankTypeRuleWrite(match=RuleMatch.CONTAINS, text="edf", is_credit=False, type=kind)
        return preview_rule(session, USER, master_key, rule).recurring

    assert preview(Type.SAVING) == [EDF_NAME]
    assert preview(Type.EXPENSE) == []


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def _listed(session: Session, master_key: str, today: date):
    return {item.name: item for item in list_recurring(session, USER, master_key, today=today).items}


def test_status_on_the_day_and_an_account_known_only_up_to_a_sync(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF))
    _synced(session, master_key, CURRENT, date(2026, 9, 18))
    # Last debit the 5th of March 2026: a week's grace past the 5th of April,
    # then late while two more due dates may be missed.
    for today, status in (
        (date(2026, 4, 12), "active"), (date(2026, 4, 13), "late"), (date(2026, 6, 10), "late"), (date(2026, 6, 11), "ended"),
    ):
        _synced(session, master_key, CURRENT, today)
        assert _listed(session, master_key, today)[EDF_NAME].status == status, today

    _synced(session, master_key, CURRENT, date(2026, 3, 20))
    stale = _listed(session, master_key, date(2026, 6, 11))[EDF_NAME]
    assert (stale.status, stale.covered_until) == ("stale", date(2026, 3, 20))


def test_a_first_debit_near_the_start_of_the_history_may_have_started_before(session: Session, master_key: str):
    _ops(
        session, master_key,
        (CURRENT, "2025-07-20", "12.00", "DBIT", "CARTE BOULANGERIE CB*0837"),
        *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF),
        *_months(CURRENT, "2025-11", 5, 10, "39.00", BASIC_FIT),
    )
    listed = _listed(session, master_key, date(2026, 4, 1))
    assert (listed[EDF_NAME].since_at_least, listed["Basic Fit"].since_at_least) == (True, False)


def test_costs_a_year_by_cadence_and_price(session: Session, master_key: str):
    _ops(
        session, master_key,
        *[(CURRENT, f"{date(2025, 9, 3) + timedelta(days=28 * k)}", "30.00", "DBIT", "PRLV SEPA FITNESS PARK") for k in range(8)],
        *_months(CURRENT, "2025-09", 8, 12, lambda k: ["40", "60", "50", "90", "70", "30", "45", "80"][k], "PRLV SEPA ENGIE"),
    )
    listed = _listed(session, master_key, date(2026, 4, 20))
    fitness, engie = listed["Fitness Park"], listed["Engie"]
    assert (fitness.cadence, fitness.annual_estimate, fitness.monthly_equivalent) == ("fourweekly", Decimal("390.00"), Decimal("32.50"))
    assert (engie.variable, engie.amount, engie.annual_estimate) == (True, Decimal("45"), Decimal("540.00"))


def test_price_changes_are_between_price_levels_only(session: Session, master_key: str):
    _ops(
        session, master_key,
        # A start-up fee, a discounted month, then the price.
        *[(CURRENT, f"{date(2026, 1, 7) + timedelta(days=28 * k)}", amount, "DBIT", "PRLV SEPA ARVERNE FITNESS")
          for k, amount in enumerate(["35.00", "10.00", "30.00", "30.00", "30.00", "30.00"])],
        *_months(CURRENT, "2025-06", 11, 5, lambda k: "60.00" if k < 8 else "90.00", EDF),
    )
    listed = _listed(session, master_key, date(2026, 5, 20))
    assert listed["Arverne Fitness"].price_changes == []
    [rise] = listed[EDF_NAME].price_changes
    assert (rise.date, rise.before, rise.after, rise.percent) == (date(2026, 2, 5), Decimal("60"), Decimal("90"), Decimal("50.0"))


def test_a_rename_and_the_refunds_are_listed_with_it(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-11", 4, 4, "4.02", "CARTE 04/11/25 AllSecur CB*0837"),
        *_months(CURRENT, "2026-03", 4, 4, "4.02", "CARTE 04/03/26 Allianz Direct CB*0837"),
        (CURRENT, "2026-05-20", "45.65", "CRDT", "VIR SEPA Allianz Direct REMBOURSEMENT"),
    )
    [item] = list_recurring(session, USER, master_key, today=date(2026, 7, 10)).items
    assert (item.name, item.occurrence_count) == ("Allianz Direct", 8)
    assert [(r.date, r.before, r.after) for r in item.renamed] == [(date(2026, 3, 4), "AllSecur", "Allianz Direct")]
    assert (item.refunds.total, [r.label for r in item.refunds.items]) == (
        Decimal("45.65"), ["VIR SEPA Allianz Direct REMBOURSEMENT"],
    )


def test_totals_hold_the_active_counted_recurring_payments_only(session: Session, master_key: str):
    today = date(2026, 4, 9)
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF),
        *_months(CURRENT, "2024-01", 8, 15, "9.99", "PRLV SEPA DEEZER"),
        *_months(CURRENT, "2026-01", 3, 2, "21.60", POCKET_MONEY),
        *_months(CURRENT, "2025-08", 8, 10, "39.00", BASIC_FIT),
    )
    _synced(session, master_key, CURRENT, today)
    basic_fit = next(tx for tx in _month_items(session, master_key, "2026-03") if tx.label == BASIC_FIT)
    decide(session, USER, master_key, basic_fit.id, RecurringDecisionKind.REFUSE)
    # Found, nothing counts yet.
    assert list_recurring(session, USER, master_key, today=today).monthly_total == Decimal("0")
    for item in list_recurring(session, USER, master_key, today=today).items:
        if item.name in (EDF_NAME, "Deezer"):
            decide(session, USER, master_key, item.transaction_id, RecurringDecisionKind.CONFIRM)

    listed = list_recurring(session, USER, master_key, today=today)
    assert (listed.monthly_total, listed.annual_total) == (Decimal("60.00"), Decimal("720.00"))
    assert [(i.name, i.state, i.status) for i in listed.items] == [
        (EDF_NAME, "confirmed", "active"), ("Marie Dupont", "candidate", "active"),
        ("Deezer", "confirmed", "ended"), ("Basic Fit", "refused", "active"),
    ]


def test_a_refund_its_supplier_abbreviates_is_still_its_refund(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-06", 8, 5, "60.00", EDF),
        (CURRENT, "2025-08-29", "44.15", "CRDT", "VIR SEPA EDF CLT PART RBT"),
        # Another supplier's refund, whose label shares a word further in.
        (CURRENT, "2025-09-16", "18.22", "CRDT", "VIR SEPA TOTALENERGIES ELECTRICITE PARTICULIERS"),
    )
    [stored] = _recurring(session, master_key)
    assert [(m.amount, m.label) for m in stored.members if m.role == "refund"] == [
        (Decimal("44.15"), "VIR SEPA EDF CLT PART RBT"),
    ]


# ---------------------------------------------------------------------------
# Recurring income
# ---------------------------------------------------------------------------

SALARY = "VIR SEPA VILMORIN & CIE SALAIRE"
# A parent's monthly transfer, among others of any amount.
ALLOWANCE = "VIR SEPA MME JEANNE MARTIN"


def _allowance(session: Session, master_key: str) -> None:
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-08", 8, 4, "250.00", ALLOWANCE, "CRDT"),
        (CURRENT, "2025-11-15", "80.00", "CRDT", ALLOWANCE),
        (CURRENT, "2026-01-20", "35.00", "CRDT", ALLOWANCE),
    )


def test_a_salary_is_offered_as_recurring_income(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2025-08", 8, 28, "1380.71", SALARY, "CRDT"))

    [stored] = _recurring(session, master_key)
    assert (stored.direction, stored.state, stored.counted) == ("income", "candidate", False)
    _confirm_all(session, master_key)
    # Listed with the income alone.
    assert list_recurring(session, USER, master_key, today=TODAY).items == []
    listed = list_recurring(session, USER, master_key, today=TODAY, direction=RecurringDirection.INCOME)
    [item] = listed.items
    assert (item.direction, item.amount) == (RecurringDirection.INCOME, Decimal("1380.71"))
    assert (listed.direction, listed.monthly_total) == (RecurringDirection.INCOME, Decimal("1380.71"))


def test_income_splits_into_recurring_and_one_off_as_the_ledger_adds_them(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-08", 8, 28, "1380.71", SALARY, "CRDT"),
        *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF),
        (CURRENT, "2026-03-12", "45.00", "CRDT", "VIR SEPA Leboncoin"),
    )
    _confirm_all(session, master_key)

    detail = real_cashflow_month(session, USER, master_key, "2026-03", today=TODAY)
    totals = detail.totals
    assert (totals.income, totals.recurring_income, totals.one_off_income) == (
        Decimal("1425.71"), Decimal("1380.71"), Decimal("45.00"),
    )
    # The payments keep their own split.
    assert (totals.recurring, totals.one_off) == (Decimal("60.00"), Decimal("0.00"))
    assert [(s.amount, s.count) for s in detail.recurring_income] == [(Decimal("1380.71"), 1)]
    assert [s.amount for s in detail.recurring] == [Decimal("60.00")]

    ledger = build_ledger(session, USER, master_key)
    income_rows = [
        row for row in ledger.rows
        if row.recurring is not None and ledger.recurring[row.recurring].direction is RecurringDirection.INCOME
    ]
    assert sum(row.signed for row in income_rows if f"{row.day:%Y-%m}" == "2026-03") == totals.recurring_income
    year = real_cashflow_year(session, USER, master_key, 2026, today=TODAY)
    assert all(m.recurring_income + m.one_off_income == m.income for m in year.months)


def test_a_parent_s_allowance_is_asked_as_recurring_income(session: Session, master_key: str):
    _allowance(session, master_key)

    [stored] = _recurring(session, master_key)
    assert (stored.direction, stored.state, stored.question) == ("income", "candidate", True)
    carrier = next(tx for tx in _month_items(session, master_key, "2026-03") if tx.id == stored.carrier)
    assert carrier.flow_question is None
    assert carrier.recurring_question.direction is RecurringDirection.INCOME
    decided = decide(session, USER, master_key, stored.carrier, RecurringDecisionKind.CONFIRM)
    assert (decided.direction, decided.state) == (RecurringDirection.INCOME, RecurringState.CONFIRMED)
    tagged = next(tx for tx in _month_items(session, master_key, "2026-03") if tx.id == stored.carrier)
    assert tagged.recurring.direction is RecurringDirection.INCOME
    assert (tagged.cashflow_type, tagged.type_source) == (Type.INCOME, TypeSource.RECURRING)


def test_what_the_income_brings_and_what_is_still_expected_this_month(session: Session, master_key: str):
    today = date(2026, 4, 9)
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-08", 8, 28, "1380.71", SALARY, "CRDT"),
        *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF),
    )
    _synced(session, master_key, CURRENT, today)
    _confirm_all(session, master_key)

    year = real_cashflow_year(session, USER, master_key, 2026, today=today)
    assert (year.running_recurring, year.running_recurring_income) == (Decimal("60.00"), Decimal("1380.71"))
    current = real_cashflow_current(session, USER, master_key, today=today)
    assert [(due.date, due.amount) for due in current.upcoming_income] == [(date(2026, 4, 28), Decimal("1380.71"))]
    assert current.upcoming_income_amount == Decimal("1380.71")
    # Expected income never joins what is still to be spent.
    assert [due.amount for due in current.upcoming] == [Decimal("60.00")]


def test_an_income_takes_the_natures_of_income_only(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2025-08", 8, 28, "1380.71", SALARY, "CRDT"))
    [item] = list_recurring(session, USER, master_key, today=TODAY, direction=RecurringDirection.INCOME).items
    decided = decide(session, USER, master_key, item.transaction_id, RecurringDecisionKind.CONFIRM)

    assert update(session, USER, master_key, decided.id, {"nature": RecurringNature.SALARY}).nature is RecurringNature.SALARY
    with pytest.raises(NatureMismatchError):
        update(session, USER, master_key, decided.id, {"nature": RecurringNature.HOUSING})


def test_a_payment_and_an_income_are_never_merged(session: Session, master_key: str):
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-08", 8, 28, "1380.71", SALARY, "CRDT"),
        *_months(CURRENT, "2025-08", 8, 5, "60.00", EDF),
    )
    [salary] = list_recurring(session, USER, master_key, today=TODAY, direction=RecurringDirection.INCOME).items
    [edf] = list_recurring(session, USER, master_key, today=TODAY).items
    decided = decide(session, USER, master_key, salary.transaction_id, RecurringDecisionKind.CONFIRM)

    with pytest.raises(DirectionMismatchError):
        merge(session, USER, master_key, decided.id, other_transaction_id=edf.transaction_id)


def test_a_refused_income_past_the_threshold_waits_to_be_sorted(session: Session, master_key: str):
    # « Pas un revenu récurrent » says nothing of how it counts: past the
    # threshold, its credits keep their flow question in « À trier ».
    _allowance(session, master_key)
    _ops(session, master_key, *_months(CURRENT, "2025-08", 8, 10, "9.00", "VIR SEPA MANGOPAY REMBOURSEMENT", "CRDT"))
    for stored in _recurring(session, master_key):
        decide(session, USER, master_key, stored.carrier, RecurringDecisionKind.REFUSE)

    assert {s.state for s in _recurring(session, master_key)} <= {"refused"}
    queue = review_queue(session, USER, master_key)
    flows = {q.transaction.label: q.operation_count for q in queue.questions if q.kind.value == "flow"}
    assert flows == {ALLOWANCE: 10}


def test_a_monthly_transfer_to_the_pea_asks_past_its_recurring_and_leaves_it_on_yes(session: Session, master_key: str):
    """A yes counts it as an investment, whatever rhythm it keeps, even once
    confirmed as a recurring payment; undone, that one comes back by itself."""
    _ops(session, master_key, *_months(CURRENT, "2025-11", 4, 5, "200.00", "VIR Virement vers PEA"))
    _pea(session, master_key)
    for period in ("2025-11", "2025-12", "2026-01", "2026-02"):
        _deposit(session, master_key, f"{period}-05", "200")
    _confirm_all(session, master_key)
    [asked] = [tx for tx in _month_items(session, master_key, "2026-02") if tx.flow_question]
    assert (asked.type_source, asked.flow_question.operation_count) == (TypeSource.RECURRING, 4)

    record_contribution_decision(
        session, USER, master_key, asked.id, asked.contribution.id, BankContributionDecisionKind.CONTRIBUTION,
    )

    assert _recurring(session, master_key) == []
    [tx] = _month_items(session, master_key, "2025-11")
    assert (tx.type_source, tx.recurring) == (TypeSource.CONTRIBUTION, None)
    said = next(item for item in action_history(session, USER, master_key) if item.kind.value == "contribution")
    undo_action(session, USER, master_key, said.kind, said.id)
    assert [(s.state, len(s.members)) for s in _recurring(session, master_key)] == [("confirmed", 4)]


def test_a_no_leaves_the_transfer_in_its_recurring(session: Session, master_key: str):
    _ops(session, master_key, *_months(CURRENT, "2025-11", 4, 5, "200.00", "VIR Virement vers PEA"))
    _pea(session, master_key)
    _deposit(session, master_key, "2026-02-05", "200")
    [asked] = [tx for tx in _month_items(session, master_key, "2026-02") if tx.flow_question]

    record_contribution_decision(
        session, USER, master_key, asked.id, asked.contribution.id, BankContributionDecisionKind.NOT_CONTRIBUTION,
    )

    [stored] = _recurring(session, master_key)
    [tx] = _month_items(session, master_key, "2026-02")
    assert (len(stored.members), tx.type_source, tx.flow_question) == (4, TypeSource.RECURRING, None)


def test_the_month_without_recurring_leaves_them_out_of_this_month_and_the_median_alike(
    session: Session, master_key: str,
):
    today = date(2026, 4, 9)
    _ops(
        session, master_key,
        *_months(CURRENT, "2025-08", 9, 5, "60.00", EDF),
        (CURRENT, "2026-03-03", "40.00", "DBIT", "CARTE BOULANGERIE DU COIN"),
        (CURRENT, "2026-04-03", "25.00", "DBIT", "CARTE LIBRAIRIE DES HALLES"),
    )
    _synced(session, master_key, CURRENT, today)
    _confirm_all(session, master_key)

    current = real_cashflow_current(session, USER, master_key, today=today)
    assert current.spent_to_date == Decimal("85.00")
    variable = current.without_recurring
    assert variable.spent_to_date == Decimal("25.00")
    # The median months lose their electricity bill too: only March's bakery is left.
    assert variable.median_month == Decimal("0")
    assert [point.spent for point in variable.curve[:5]] == [Decimal("0"), Decimal("0"), *[Decimal("25.00")] * 3]
