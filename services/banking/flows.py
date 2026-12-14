"""
Observed cash flows: what actually moved on the linked accounts.

The counterpart of `services/cashflow.py`, which holds what the user *declared*
would move. Everything here is derived from stored `BankTransaction` rows, so it
needs no network and no Enable Banking credentials.

Two readers share one pipeline — load, pair the internal transfers, aggregate —
so the monthly totals and the list of a month's operations can never disagree:
`compute_real_flows` sums months, `list_month_transactions` lists one of them.

Deliberately bank-agnostic. It reads only the three fields the Enable Banking
contract marks required on every transaction — amount, currency and
`credit_debit_indicator` — plus the status. It never parses a label's format,
which is each bank's own invention (Boursorama writes `CARTE 03/08/25 AIRBNB *
HMFYWK533K`); a label is only read as a set of words (`labels.py`). The
structured fields — `merchant_category_code`, `bank_transaction_code`,
`creditor` — are empty on all 4 240 real rows captured so far.

Rules: docs/bank-sorting.md — R7 to R26 (pairing and questions), R51 (one reading,
`_filed`), R52 (`transfer_patterns` and its digest), R54 (separated labels). A
behaviour change updates the rule and the journal there.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import NamedTuple

from sqlmodel import Session, select

from dtos.banking import (
    BankEntryCreate,
    BankContributionMatch,
    BankFlowCurrencyTotal,
    BankFlowMonth,
    BankFlowQuestion,
    BankFlowsResponse,
    BankLabelSeparationItem,
    BankLabelSeparationPreview,
    BankReviewItem,
    BankReviewKind,
    BankQuestionThreshold,
    BankReviewQueue,
    BankReviewYear,
    BankUnfacedContribution,
    BankRecurringQuestion,
    BankRecurringTag,
    RecurringDirection,
    BankTransactionItem,
    BankTransactionsResponse,
    BankTransferDecisionKind,
    BankTransactionTypeResult,
    BankTransferAlternative,
    BankTransferStatus,
    BankRulePreviewKept,
    BankRulePreviewOperation,
    BankRulePreviewRule,
    BankTypeRuleItem,
    BankTypeRulePreview,
    BankTypeRuleWrite,
    CashflowType,
    TypeScope,
    TypeSource,
)
from models.bank import BankAccount
from models.banking import BankAccountLink, BankTransaction
from models.currency import BASE_CURRENCY
from models.enums import BankAccountType
from models.user import UserSettings
from services.banking import recurring_series
from services.banking import transfer_patterns as stored_patterns
from services.banking.cashflow_types import Resolution, pair_type, resolve_type
from services.banking.contributions import (
    Candidate,
    Contribution,
    Contributions,
    Match,
    fits,
    load_contributions,
    match_candidates,
    unfaced,
)
from services.banking.contribution_decisions import (
    ContributionDecisions,
    drop_yes,
    hidden_contributions,
    load_contribution_decisions,
)
from services.banking.label_separations import load_separations, save_separation
from services.banking.labels import label_signature, label_words
from services.banking.linking import readable_account_bidxs
from services.banking.recurring_decisions import load_decisions as load_recurring_decisions
from services.banking.settlement import banking_days_between
from services.banking.transactions import CREDIT, FINAL_STATUSES, ORIGIN_ADJUSTMENT, row_date, row_origin
from services.banking.transfer_decisions import (
    MAX_DECISION_DAYS,
    Decisions,
    TransactionNotFoundError,
    Verdict,
    load_decisions,
    record_decision,
)
from services.banking.transfer_patterns import FlowCarrier, TransferPatterns
from services.banking.type_rules import (
    RuleNotFoundError,
    TypeRule,
    TypeRules,
    drop_label_rule,
    fold_text,
    load_rules,
    save_rule,
    save_written_rule,
    written_pattern,
)
from services.encryption import decrypt_data, encrypt_data, hash_index

logger = logging.getLogger(__name__)


# How far apart the two legs of one internal transfer may be dated, in banking
# days. Counted in calendar days, a Thursday debit landing on Monday or a card
# top-up booked after Easter reads as five days apart for what is one working
# day of settlement — measured on real data, those were the pairs being missed.
TRANSFER_TOLERANCE_BANKING_DAYS = 2
# Beyond this, no calendar holds enough closed days to stay inside the tolerance.
_TRANSFER_MAX_CALENDAR_DAYS = 10

# A refund lands on the account that paid, within this many days of the payment.
REFUND_MAX_DAYS = 30
# A rejected transfer comes back within days, under the label it left with.
REJECTION_MAX_DAYS = 3
# A word on more than this share of one side of an account says nothing about
# which operations belong together: "CARTE" on debits, "AVOIR" or "VIR" on credits.
COMMON_WORD_SHARE = 0.05
# Below this many occurrences a word is never common: on an account holding a
# handful of operations, the share alone would call every word common.
COMMON_WORD_MIN_COUNT = 3

# Regulated French savings accounts only ever move money to and from their
# holder's own current account: a pair touching one is a transfer by law. A
# generic SAVINGS account carries no such rule.
REGULATED_SAVINGS = frozenset({
    BankAccountType.LIVRET_A, BankAccountType.LIVRET_DEVE, BankAccountType.LEP,
    BankAccountType.LDD, BankAccountType.PEL, BankAccountType.CEL,
})

# Every account holding money set aside, regulated or not: a transfer with one
# of these on exactly one side is saving, not spending.
SAVINGS_ACCOUNTS = REGULATED_SAVINGS | {BankAccountType.SAVINGS}

# Notes and coins: what leaves one is spent, never offered as a pair nor asked
# about (R55). What enters one is read like any credit.
CASH_ACCOUNTS = frozenset({BankAccountType.CASH})

# The pairs kept out of the totals. A suggested pair is only offered: until the
# user settles it, both legs count — measured, most pairs seen once were a third
# party refunding a purchase, not a transfer.
DEDUCTED = frozenset({
    BankTransferStatus.SAVINGS, BankTransferStatus.RECURRING, BankTransferStatus.LEARNED,
    BankTransferStatus.CONFIRMED, BankTransferStatus.REVERSAL, BankTransferStatus.REFUND,
})
_CANCELLATIONS = frozenset({BankTransferStatus.REVERSAL, BankTransferStatus.REFUND})

# What a flow question offers. A credit may be income, a refund (typed as an
# expense taken back), money taken back from savings or an investment, or
# nothing at all; a transfer sent, anything but income.
CREDIT_CHOICES = [
    CashflowType.INCOME, CashflowType.EXPENSE, CashflowType.SAVING, CashflowType.INVESTMENT, CashflowType.NEUTRAL,
]
DEBIT_CHOICES = [CashflowType.EXPENSE, CashflowType.SAVING, CashflowType.INVESTMENT, CashflowType.NEUTRAL]

# A label whose operations add up to less than this over the whole history asks
# nothing: its default stands. Measured on 53 months of real operations, 186
# labels asked; under 100 € sat 85 of them, 2 393 € in all — 1.4 % of what the
# questions weighed. A label that grows past it later starts asking.
FLOW_QUESTION_MIN_AMOUNT = Decimal("100")

# A debit nothing faces asks from this amount unless the user moves it. Measured
# on four years of one history: 20 operations at 500 €, 139 at 100 €, 6 at
# 1 000 € — a quarter of a median monthly wage, past most everyday spending.
DEFAULT_QUESTION_THRESHOLD = Decimal("500")

DEFAULT_MONTHS = 12
MAX_MONTHS = 120


class UnknownAccountError(LookupError):
    """The account filter names no bank account of this user."""


class PairedOperationError(ValueError):
    """A paired operation takes its type from its pair, undone by a transfer decision."""


class LabelRequiredError(ValueError):
    """Only an operation with a label can type the operations reading like it."""


class OutsideLabelError(ValueError):
    """Operations ticked together share an account and a direction, as the
    operations of one label do."""


class SeparatedLabelError(ValueError):
    """A separated label types its operations one by one: no rule given from
    an answer reaches it."""


class _Movement(NamedTuple):
    row: BankTransaction
    account_bidx: str
    period: str
    day: date | None
    amount: Decimal
    currency: str
    is_credit: bool
    is_final: bool
    origin: str | None = None

    @property
    def adjustment(self) -> bool:
        """It moves the balance and nothing else (docs/bank-ledger.md)."""
        return self.origin == ORIGIN_ADJUSTMENT


class _TransferLeg(NamedTuple):
    other: int
    status: BankTransferStatus
    # On an offered pair, the leg its question is asked on: the debit, or the
    # one operation others as close compete for.
    asks: bool = False
    # Those others, on the asking leg: what the user may pick instead of `other`.
    alternatives: tuple[int, ...] = ()


class _Accounts(NamedTuple):
    """The user's bank accounts, keyed by the blind index movements carry."""
    by_bidx: dict[str, BankAccount]
    # Only those whose movements a reader may sum (see readable_account_bidxs).
    readable: list[str]
    # Linked accounts only: the first day the bank's history covers, None when
    # it has served nothing yet. What lies before was imported, and can go.
    bank_from: dict[str, date | None] = {}


class _Pairing(NamedTuple):
    """What the pairing needs beyond the movements themselves."""
    master_key: str
    decisions: Decisions
    patterns: TransferPatterns
    savings: frozenset[str]
    cash: frozenset[str] = frozenset()


class _Filing(NamedTuple):
    """What reading how each operation counts needs, loaded once per request."""
    master_key: str
    savings: frozenset[str]
    rules: TypeRules
    patterns: TransferPatterns
    # Movement index -> the deposit or withdrawal the user declared facing it.
    # Resolved over the whole set of movements, since a deposit proves one of
    # them at most (services/banking/contributions.py).
    contributions: dict[int, Match]
    # The movements the user said are the declared movement they face.
    confirmed: frozenset[int] = frozenset()
    # (bank account, label signature, investment account) of those, drawn from
    # the whole history: the next exact match of that shape proves itself.
    validated: frozenset[tuple[str, str, str]] = frozenset()
    # A debit nothing faces asks past this amount (the user's setting).
    threshold: Decimal = DEFAULT_QUESTION_THRESHOLD
    # Every deposit and withdrawal the user declared, faced or not.
    declared: Contributions = Contributions()
    cash: frozenset[str] = frozenset()
    regulated: frozenset[str] = frozenset()


@dataclass
class _Totals:
    currency: str
    months: list[BankFlowMonth]
    pending_count: int
    pending_inflow: Decimal
    pending_outflow: Decimal
    transfers_count: int
    transfers_amount: Decimal
    questions_count: int
    reversals_count: int
    reversals_amount: Decimal
    other_currencies: list[BankFlowCurrencyTotal]


def _months_back(anchor: date, months: int) -> list[str]:
    """The `months` "YYYY-MM" periods ending on `anchor`'s own month."""
    periods = []
    year, month = anchor.year, anchor.month
    for _ in range(months):
        periods.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(periods))


def _shift_period(period: str, months: int) -> str:
    year, month = (int(part) for part in period.split("-"))
    index = year * 12 + (month - 1) + months
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _awaits_its_deposit(movement: _Movement, master_key: str) -> bool:
    """A payment out of a wallet the user typed as Non compté: money deposited
    on an account the bank has not reported yet (R56)."""
    override = movement.row.type_override_enc
    return override is not None and decrypt_data(override, master_key) == CashflowType.NEUTRAL.value


def _internal_transfer_legs(
    movements: list[_Movement], pairing: _Pairing | None = None, deposited: Collection[str] = frozenset()
) -> dict[int, _TransferLeg]:
    """Movements that pair up — as one transfer between the user's own accounts,
    or as an operation and its cancellation on one — each index mapped to its
    other leg's, with how sure the pair is.

    A transfer inflates both sides of the summary: it leaves one linked account
    and lands on another, so counting it makes the user look like they earn and
    spend money they merely moved. Candidates are found on the only signals
    every bank supplies — opposite direction, identical amount and currency,
    different accounts, dates close together. Those signals alone cannot tell a
    transfer from a third party refunding a purchase to the cent on the other
    account, so each pair is then settled, first rule that applies:

    1. the user bound it (services/banking/transfer_decisions.py);
    2. it touches a regulated savings account — unless another operation as
       close, of another account or label, could be the other leg: then it is
       offered, with that other one to pick instead;
    3. its shape recurs across the history (services/banking/transfer_patterns.py);
    4. both labels read like pairs the user confirmed;
    5. otherwise it is only suggested, and both legs keep counting — most often
       a third party paying back a purchase, which the pair cancels as well.

    Refunds on one account come between the last two: same amount, the credit
    within a month of the debit, and a word the two labels share that the
    account does not use everywhere — the merchant's name.

    An operation the user said is a deposit or withdrawal they declared, while
    that yes holds, is past all of them: only a pair the user bound takes it.

    One-to-one, and settled globally, closest pairs first: walking the debits in
    date order let an earlier coincidental debit claim a credit whose true debit
    was booked the next day, leaving both that debit and the true pair unmatched.

    Without `pairing`, every candidate comes back suggested: the bare structure
    the patterns are counted on, without the `deposited` operations.
    """
    paired: dict[int, _TransferLeg] = {}
    if pairing:
        deposited = pairing.patterns.deposited

    def claim(debit: int, credit: int, status: BankTransferStatus) -> None:
        paired[debit] = _TransferLeg(credit, status)
        paired[credit] = _TransferLeg(debit, status)

    decisions = pairing.decisions if pairing else Decisions()
    ref_of: list[str | None] = [None] * len(movements)
    if pairing and decisions:
        ref_of = [hash_index(m.row.uuid, pairing.master_key) for m in movements]
    refs = {ref: i for i, ref in enumerate(ref_of) if ref is not None}
    for (debit_ref, credit_ref), kind in decisions.bound.items():
        debit, credit = refs.get(debit_ref), refs.get(credit_ref)
        if debit is None or credit is None or debit in paired or credit in paired:
            continue
        d, c = movements[debit], movements[credit]
        # A pending movement can be rewritten when it books: a decision about
        # what it used to say no longer holds.
        same_account = d.account_bidx == c.account_bidx
        if (
            d.adjustment or c.adjustment or d.is_credit or not c.is_credit or d.amount != c.amount or d.currency != c.currency
            or same_account != (kind is BankTransferDecisionKind.REVERSAL)
        ):
            continue
        claim(debit, credit, BankTransferStatus.REVERSAL if same_account else BankTransferStatus.CONFIRMED)
    rejected = {
        (refs[debit_ref], refs[credit_ref])
        for debit_ref, credit_ref in decisions.rejected
        if debit_ref in refs and credit_ref in refs
    }

    words: dict[int, frozenset[str]] = {}

    def words_of(index: int) -> frozenset[str]:
        if index not in words:
            label = movements[index].row.remittance_enc
            words[index] = label_words(decrypt_data(label, pairing.master_key)) if label and pairing else frozenset()
        return words[index]

    def verdict(index: int) -> Verdict | None:
        movement = movements[index]
        return decisions.memory.verdict(
            movement.account_bidx, movement.is_credit, words_of(index), ref_of[index]
        )

    by_key: dict[tuple[str, Decimal], tuple[list[int], list[int]]] = defaultdict(lambda: ([], []))
    for index, movement in enumerate(movements):
        if (
            movement.day is not None and index not in paired and not movement.adjustment
            and movement.row.uuid not in deposited
            # Only a pair the user bound takes money paid out of a wallet (R55),
            # or one offered to a payment out they said was deposited (R56).
            and not (
                pairing and not movement.is_credit and movement.account_bidx in pairing.cash
                and not _awaits_its_deposit(movement, pairing.master_key)
            )
        ):
            by_key[(movement.currency, movement.amount)][movement.is_credit].append(index)

    settled: list[tuple[int, int, int, int, BankTransferStatus]] = []
    offered: list[tuple[int, int, int, int, BankTransferStatus]] = []
    refunds: list[tuple[int, int, int, BankTransferStatus]] = []
    for debits, credits in by_key.values():
        for debit in debits:
            d = movements[debit]
            for credit in credits:
                c = movements[credit]
                if (debit, credit) in rejected:
                    continue
                if c.account_bidx == d.account_bidx:
                    gap = (c.day - d.day).days
                    if pairing and 0 <= gap <= REFUND_MAX_DAYS and (
                        _share_a_telling_word(pairing.patterns, d, c, words_of(debit), words_of(credit))
                        or _repeats_the_whole_label(gap, words_of(debit), words_of(credit))
                    ):
                        refunds.append((gap, debit, credit, BankTransferStatus.REFUND))
                    continue
                calendar_gap = abs((c.day - d.day).days)
                if calendar_gap > _TRANSFER_MAX_CALENDAR_DAYS:
                    continue
                banking_gap = banking_days_between(d.day, c.day)
                if banking_gap > TRANSFER_TOLERANCE_BANKING_DAYS:
                    continue
                status = _transfer_status(pairing, d, c, debit, credit, verdict) if pairing else BankTransferStatus.SUGGESTED
                if status is None:
                    continue
                # The calendar gap breaks ties: Friday to Sunday is zero banking
                # days, and still further apart than a same-day leg.
                entry = (banking_gap, calendar_gap, debit, credit, status)
                (offered if status is BankTransferStatus.SUGGESTED else settled).append(entry)

    contested = _contested(settled, movements)
    settled = [entry for entry in settled if entry not in contested]
    offered += [(*entry[:-1], BankTransferStatus.SUGGESTED) for entry in contested]
    for tier in (settled, refunds, offered):
        free = [entry for entry in sorted(tier) if entry[-3] not in paired and entry[-2] not in paired]
        for debit, credit, status in _closest_complete_matching(free):
            claim(debit, credit, status)
    _ask_offered(paired, offered, movements, {entry[-3:-1] for entry in contested})
    return paired


def _kind(movements: list[_Movement], index: int) -> tuple[str, str | None]:
    """What tells two candidates apart: two operations of one account and one
    label shape are interchangeable, whichever takes the leg."""
    return movements[index].account_bidx, movements[index].row.label_signature_bidx


def _contested(settled: list[tuple], movements: list[_Movement]) -> set[tuple]:
    """The savings pairs another operation as close could have made instead, of
    another account or label: the law says the money stayed the user's, not
    which of the two it is (docs/bank-sorting.md). They are only offered."""
    contested: set[tuple] = set()
    savings = [entry for entry in settled if entry[-1] is BankTransferStatus.SAVINGS]
    for shared, rival in ((-3, -2), (-2, -3)):
        by_leg: dict[int, list[tuple]] = defaultdict(list)
        for entry in savings:
            by_leg[entry[shared]].append(entry)
        for entries in by_leg.values():
            closest = min(entry[:2] for entry in entries)
            tied = [entry for entry in entries if entry[:2] == closest]
            if len({_kind(movements, entry[rival]) for entry in tied}) > 1:
                contested.update(tied)
    return contested


def _ask_offered(
    paired: dict[int, _TransferLeg], offered: list[tuple], movements: list[_Movement],
    contested: set[tuple[int, int]],
) -> None:
    """Which leg of each offered pair asks, and what it may pick instead: the
    operations as close as its other leg, still free, one of each kind. A
    contested savings pair whose rivals all found a pair of their own is no
    longer in doubt, and settles as it would have."""
    gaps = {entry[-3:-1]: entry[:2] for entry in offered}
    credits_of: dict[int, list[int]] = defaultdict(list)
    debits_of: dict[int, list[int]] = defaultdict(list)
    for debit, credit in gaps:
        credits_of[debit].append(credit)
        debits_of[credit].append(debit)

    def rivals(debit: int, credit: int, on_debit: bool) -> list[int]:
        """The free operations as close as the chosen one, for the shared leg."""
        chosen = credit if on_debit else debit
        seen = {_kind(movements, chosen)}
        found = []
        for other in sorted(credits_of[debit] if on_debit else debits_of[credit]):
            pair = (debit, other) if on_debit else (other, credit)
            kind = _kind(movements, other)
            if other not in paired and gaps[pair] == gaps[(debit, credit)] and kind not in seen:
                seen.add(kind)
                found.append(other)
        return found

    for debit, leg in list(paired.items()):
        if movements[debit].is_credit or leg.status is not BankTransferStatus.SUGGESTED:
            continue
        credit = leg.other
        other_credits = rivals(debit, credit, on_debit=True)
        other_debits = rivals(debit, credit, on_debit=False)
        if not other_credits and not other_debits and (debit, credit) in contested:
            paired[debit] = leg._replace(status=BankTransferStatus.SAVINGS)
            paired[credit] = paired[credit]._replace(status=BankTransferStatus.SAVINGS)
            continue
        asker, others = (credit, other_debits) if other_debits and not other_credits else (debit, other_credits)
        paired[asker] = paired[asker]._replace(asks=True, alternatives=tuple(others))


def _closest_complete_matching(
    candidates: list[tuple],
) -> list[tuple[int, int, BankTransferStatus]]:
    """Closest pairs first, then no leg left out that could have been paired.

    Closest-first alone strands a leg whenever two debits of one amount sit a
    day either side of two credits: the first pair formed takes the credit the
    other debit needed, while swapping would have paired all four. Each debit
    left over then looks for such a swap (Kuhn's augmenting paths) — which only
    ever adds pairs, never undoes the closest-first choice where no swap helps.
    `candidates` come sorted, each ending with (debit, credit, status).
    """
    credit_of: dict[int, int] = {}
    debit_of: dict[int, int] = {}
    status: dict[tuple[int, int], BankTransferStatus] = {}
    options: dict[int, list[int]] = defaultdict(list)
    for *_, debit, credit, pair_status in candidates:
        status[(debit, credit)] = pair_status
        options[debit].append(credit)
        if debit not in credit_of and credit not in debit_of:
            credit_of[debit], debit_of[credit] = credit, debit

    def augment(debit: int, visited: set[int]) -> bool:
        for credit in options[debit]:
            if credit in visited:
                continue
            visited.add(credit)
            if credit not in debit_of or augment(debit_of[credit], visited):
                credit_of[debit], debit_of[credit] = credit, debit
                return True
        return False

    for debit in list(options):
        if debit not in credit_of:
            augment(debit, set())
    return [(debit, credit, status[(debit, credit)]) for debit, credit in credit_of.items()]


def _transfer_status(
    pairing: _Pairing, d: _Movement, c: _Movement, debit: int, credit: int, verdict
) -> BankTransferStatus | None:
    """How sure a candidate transfer is. Never read from a label's vocabulary
    (docs/bank-sorting.md): a pair nothing proves is only offered, and an
    offered pair moves no total."""
    if d.account_bidx in pairing.savings or c.account_bidx in pairing.savings:
        return BankTransferStatus.SAVINGS
    if pairing.patterns.recurs(
        d.account_bidx, c.account_bidx, d.row.label_signature_bidx, c.row.label_signature_bidx
    ):
        return BankTransferStatus.RECURRING
    if pairing.decisions.memory and (verdict(debit), verdict(credit)) == (Verdict.OWN, Verdict.OWN):
        return BankTransferStatus.LEARNED
    return BankTransferStatus.SUGGESTED


def _share_a_telling_word(
    patterns: TransferPatterns, d: _Movement, c: _Movement, debit_words: frozenset[str], credit_words: frozenset[str]
) -> bool:
    """Whether a payment and a credit of its amount on the same account name the
    same thing. Each label is stripped of the words the other side of the
    account uses everywhere, so a shared "CB" proves nothing and a shared
    merchant name does."""
    telling_debit = debit_words - patterns.common(d.account_bidx, is_credit=True)
    telling_credit = credit_words - patterns.common(c.account_bidx, is_credit=False)
    return bool(telling_debit & telling_credit)


def _repeats_the_whole_label(gap: int, debit_words: frozenset[str], credit_words: frozenset[str]) -> bool:
    """Whether a credit within days carries every word of the payment's label:
    a rejected transfer ("REJ VIR INST JEAN MARTIN") names only words the user's
    own transfers make too common to tell anything."""
    return gap <= REJECTION_MAX_DAYS and bool(debit_words) and debit_words <= credit_words


def _user_accounts(session: Session, user_uuid: str, master_key: str) -> _Accounts:
    user_bidx = hash_index(user_uuid, master_key)
    by_bidx = {
        hash_index(account.uuid, master_key): account
        for account in session.exec(
            select(BankAccount).where(BankAccount.user_uuid_bidx == user_bidx)
        ).all()
    }
    # `BankAccountLink.bank_account_uuid_bidx` and `BankTransaction.account_id_bidx`
    # are the same blind index of the same CapitalView account uuid. Linked
    # accounts and CSV-imported ones alike.
    bank_from = {
        link.bank_account_uuid_bidx: (
            date.fromisoformat(decrypt_data(link.history_served_from_enc, master_key))
            if link.history_served_from_enc else None
        )
        for link in session.exec(select(BankAccountLink).where(BankAccountLink.user_uuid_bidx == user_bidx)).all()
    }
    return _Accounts(by_bidx, readable_account_bidxs(session, user_bidx, master_key), bank_from)


def _links(session: Session, user_uuid: str, master_key: str) -> dict[str, date]:
    """Each linked account's last successful sync, by its blind index."""
    return {
        link.bank_account_uuid_bidx: link.last_synced_at
        for link in session.exec(
            select(BankAccountLink).where(BankAccountLink.user_uuid_bidx == hash_index(user_uuid, master_key))
        ).all()
    }


def _covered_until(account: BankAccount | None, synced: date | None, last: date | None) -> date | None:
    """The last day an account's operations are known complete: its last sync
    when a bank feeds it, else its last operation — or later, up to the day the
    user vouched nothing more had happened."""
    known = [day for day in (synced or last, account.history_confirmed_on if account else None) if day]
    return max(known) if known else None


def _scope(accounts: _Accounts, account_id: str | None, master_key: str) -> list[str]:
    """The accounts a reader asked about, among those it may read."""
    if account_id is None:
        return accounts.readable
    bidx = hash_index(account_id, master_key)
    if bidx not in accounts.by_bidx:
        raise UnknownAccountError(account_id)
    # A manual account nobody imported anything into is the user's, but has
    # nothing to show: an empty answer, not a missing one.
    return [bidx] if bidx in accounts.readable else []


def _load_movements(
    session: Session, master_key: str, account_bidxs: list[str], periods: list[str] | None
) -> list[_Movement]:
    """The movements of `periods` (every one when None), sorted.

    Sorted before anything reads an index: the database returns rows in no
    promised order, and transfer pairing would otherwise hand back a different
    answer for the same data from one call to the next.
    """
    query = select(BankTransaction).where(
        BankTransaction.account_id_bidx.in_(account_bidxs)  # type: ignore[attr-defined]
    )
    period_of: dict[str, str] = {}
    if periods is not None:
        period_of = {hash_index(p, master_key): p for p in periods}
        query = query.where(BankTransaction.period_bidx.in_(list(period_of)))  # type: ignore[attr-defined]

    movements: list[_Movement] = []
    for row in session.exec(query).all():
        day = row_date(row, master_key)
        movements.append(_Movement(
            row=row,
            account_bidx=row.account_id_bidx,
            period=period_of[row.period_bidx] if periods is not None else (f"{day:%Y-%m}" if day else ""),
            day=day,
            amount=Decimal(decrypt_data(row.amount_enc, master_key)),
            currency=decrypt_data(row.currency_enc, master_key),
            is_credit=decrypt_data(row.credit_debit_enc, master_key) == CREDIT,
            is_final=decrypt_data(row.status_enc, master_key) in FINAL_STATUSES,
            origin=row_origin(row, master_key),
        ))
    movements.sort(
        key=lambda m: (m.day or date.min, m.account_bidx, m.amount, m.is_credit, m.row.uuid)
    )
    return movements


def _pairing(session: Session, user_uuid: str, master_key: str, accounts: _Accounts) -> _Pairing:
    return _Pairing(
        master_key=master_key,
        decisions=load_decisions(session, user_uuid, master_key),
        patterns=transfer_patterns(session, user_uuid, master_key, accounts),
        savings=_regulated_savings(accounts, master_key),
        cash=_cash_accounts(accounts, master_key),
    )


def _regulated_savings(accounts: _Accounts, master_key: str) -> frozenset[str]:
    return _accounts_of_types(accounts, REGULATED_SAVINGS, master_key)


def _savings_accounts(accounts: _Accounts, master_key: str) -> frozenset[str]:
    return _accounts_of_types(accounts, SAVINGS_ACCOUNTS, master_key)


def _cash_accounts(accounts: _Accounts, master_key: str) -> frozenset[str]:
    return _accounts_of_types(accounts, CASH_ACCOUNTS, master_key)


def _accounts_of_types(accounts: _Accounts, types: frozenset[BankAccountType], master_key: str) -> frozenset[str]:
    return frozenset(
        bidx for bidx, account in accounts.by_bidx.items()
        if decrypt_data(account.account_type_enc, master_key) in types
    )


def _filing(
    session: Session,
    user_uuid: str,
    master_key: str,
    accounts: _Accounts,
    patterns: TransferPatterns,
    movements: list[_Movement],
    transfer_legs: dict[int, _TransferLeg],
) -> _Filing:
    """Everything the reading needs, the movements included: the deposits facing
    them are matched one for one, which no single operation can decide alone.

    Every reader passes the movements it loaded, so they all read one operation
    the same way — the whole point of `_filed`.
    """
    declared = load_contributions(session, user_uuid, master_key)
    contributions, confirmed = _contributions(
        movements, transfer_legs, declared, load_contribution_decisions(session, user_uuid, master_key), master_key,
    )
    return _Filing(
        master_key=master_key,
        savings=_savings_accounts(accounts, master_key),
        regulated=_regulated_savings(accounts, master_key),
        rules=load_rules(session, user_uuid, master_key),
        patterns=patterns,
        contributions=contributions,
        confirmed=confirmed,
        validated=patterns.contribution_shapes,
        threshold=question_threshold(session, user_uuid, master_key),
        declared=declared,
        cash=_cash_accounts(accounts, master_key),
    )


def question_threshold(session: Session, user_uuid: str, master_key: str) -> Decimal:
    """The amount past which a debit nothing faces asks, as the user set it."""
    stored = session.exec(
        select(UserSettings.bank_question_threshold).where(
            UserSettings.user_uuid_bidx == hash_index(user_uuid, master_key)
        )
    ).first()
    return Decimal(stored) if stored is not None else DEFAULT_QUESTION_THRESHOLD


def _contributions(
    movements: list[_Movement],
    transfer_legs: dict[int, _TransferLeg],
    contributions: Contributions,
    decisions: ContributionDecisions,
    master_key: str,
) -> tuple[dict[int, Match], frozenset[int]]:
    """The declared movement facing each bank movement, where there is one, and
    the movements the user said are theirs.

    Every unpaired operation is offered, whatever its label says: a card and a
    transfer cannot be told apart without reading words (docs/bank-sorting.md).
    What the user or a rule already settled stays typed by them. A pair only
    suggested is offered too: its question shows the deposit beside the other
    leg, and the user picks (`_filed` types nothing from it meanwhile).

    The user's answers come first, while their two sides still face each other
    (services/banking/contribution_decisions.py): a yes binds the two, a no
    keeps the operation out; the rest is matched as found.
    """
    candidates = {
        index: _candidate(index, movement)
        for index, movement in enumerate(movements)
        if _may_face(movement)
        and (index not in transfer_legs or transfer_legs[index].status is BankTransferStatus.SUGGESTED)
    }
    settled: dict[int, Match] = {}
    if decisions:
        by_ref = {hash_index(contribution.ref, master_key): contribution for contribution in contributions.all()}
        for index, candidate in list(candidates.items()):
            ref = hash_index(movements[index].row.uuid, master_key)
            confirmed = by_ref.get(decisions.confirmed.get(ref, ""))
            refused = by_ref.get(decisions.refused.get(ref, ""))
            if confirmed is not None and fits(candidate, confirmed):
                settled[index] = Match(confirmed, exact=True)
                del candidates[index]
            elif refused is not None and fits(candidate, refused):
                del candidates[index]
    taken = {match.contribution for match in settled.values()}
    found = match_candidates(list(candidates.values()), contributions.without(taken))
    return {**found, **settled}, frozenset(settled)


def _deposited(
    movements: list[_Movement], contributions: Contributions, decisions: ContributionDecisions, master_key: str,
) -> frozenset[str]:
    """The operations whose yes still holds, by uuid: the pairing runs before
    any reader matches deposits, so the rebuild settles these for it."""
    if not decisions.confirmed:
        return frozenset()
    by_ref = {hash_index(contribution.ref, master_key): contribution for contribution in contributions.all()}
    held = set()
    for index, movement in enumerate(movements):
        if not _may_face(movement):
            continue
        confirmed = by_ref.get(decisions.confirmed.get(hash_index(movement.row.uuid, master_key), ""))
        if confirmed is not None and fits(_candidate(index, movement), confirmed):
            held.add(movement.row.uuid)
    return frozenset(held)


def _may_face(movement: _Movement) -> bool:
    """Whether a declared deposit or withdrawal may be this movement."""
    return (
        movement.is_final and not movement.adjustment and movement.day is not None
        and movement.currency == BASE_CURRENCY
    )


def _candidate(index: int, movement: _Movement) -> Candidate:
    return Candidate(index, movement.day, movement.amount, movement.is_credit)


def _taught(movements: list[_Movement], filing: _Filing) -> frozenset[tuple[str, str, str]]:
    """The shapes the user vouched for, across the movements read: the label,
    from its account, to the investment account of each yes."""
    return frozenset(
        _deposit_shape(movements[index], filing.contributions[index])
        for index in filing.confirmed
        if movements[index].row.label_signature_bidx is not None
    )


def _deposit_shape(movement: _Movement, match: Match) -> tuple[str, str, str]:
    return (movement.account_bidx, movement.row.label_signature_bidx, match.contribution.account_id)


def _label(movement: _Movement, master_key: str) -> str | None:
    return decrypt_data(movement.row.remittance_enc, master_key) if movement.row.remittance_enc else None


def _paired_movements(
    session: Session,
    master_key: str,
    account_bidxs: list[str],
    periods: list[str],
    pairing: _Pairing | None,
) -> tuple[list[_Movement], dict[int, _TransferLeg]]:
    """Every movement of `periods` and of the month either side, sorted, with
    the pairs settled — none when `pairing` is None.

    Loaded across *every* readable account, whatever the reader filters on
    afterwards: a transfer's other leg sits on another account by definition.
    And a month past each edge, because a transfer booked on the 30th may land
    on the 2nd — without it the first month of a window would count as spending
    what the same month reads as a transfer once it is no longer on the edge.
    """
    padded = [_shift_period(periods[0], -1), *periods, _shift_period(periods[-1], 1)]
    movements = _load_movements(session, master_key, account_bidxs, padded)
    if pairing is None:
        return movements, {}
    return movements, _internal_transfer_legs(movements, pairing)


def transfer_patterns(
    session: Session,
    user_uuid: str,
    master_key: str,
    accounts: _Accounts | None = None,
    rebuild: bool = False,
) -> TransferPatterns:
    """The user's transfer patterns, rebuilt first when the data moved since.

    The rebuild reads the whole history once: it re-derives the label signature
    of every row, counts the shape of every candidate pair, finds the words too
    common on each side of an account, and counts the pairs left for the user to
    settle once all of that applies.
    """
    accounts = accounts or _user_accounts(session, user_uuid, master_key)
    user_bidx = hash_index(user_uuid, master_key)
    savings = _regulated_savings(accounts, master_key)
    cash = _cash_accounts(accounts, master_key)
    source = stored_patterns.source_digest(session, user_bidx, accounts.readable, savings, master_key, cash)
    if not rebuild:
        stored = stored_patterns.read_patterns(session, user_bidx, source, master_key)
        if stored is not None:
            return stored

    movements = _load_movements(session, master_key, accounts.readable, None)
    labels = {
        i: decrypt_data(m.row.remittance_enc, master_key) if m.row.remittance_enc else None
        for i, m in enumerate(movements)
    }
    backfilled = False
    for i, movement in enumerate(movements):
        row = movement.row
        # Every row: a change to how labels are read (services/banking/labels.py)
        # reaches the history this way.
        signature = label_signature(labels[i])
        signature_bidx = hash_index(signature, master_key) if signature is not None else None
        if row.label_signature_bidx != signature_bidx:
            row.label_signature_bidx = signature_bidx
            session.add(row)
            backfilled = True
    if backfilled:
        session.commit()
        source = stored_patterns.source_digest(session, user_bidx, accounts.readable, savings, master_key, cash)

    patterns = TransferPatterns()
    patterns.deposited = _deposited(
        movements, load_contributions(session, user_uuid, master_key),
        load_contribution_decisions(session, user_uuid, master_key), master_key,
    )
    for debit, leg in _internal_transfer_legs(movements, deposited=patterns.deposited).items():
        d, c = movements[debit], movements[leg.other]
        if d.is_credit or d.row.label_signature_bidx is None or c.row.label_signature_bidx is None:
            continue
        key = stored_patterns.shape_key(
            d.account_bidx, c.account_bidx, d.row.label_signature_bidx, c.row.label_signature_bidx
        )
        patterns.shapes[key] = patterns.shapes.get(key, 0) + 1

    side_rows: dict[str, int] = defaultdict(int)
    side_words: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    side_labels: dict[str, set[frozenset[str]]] = defaultdict(set)
    for i, movement in enumerate(movements):
        if movement.adjustment:
            continue
        side = stored_patterns.side_key(movement.account_bidx, movement.is_credit)
        side_rows[side] += 1
        words = label_words(labels[i])
        for word in words:
            side_words[side][word] += 1
        if words:
            side_labels[side].add(words)
    patterns.common_words = {
        side: frozenset(
            w for w, n in counts.items()
            if n >= COMMON_WORD_MIN_COUNT and n > COMMON_WORD_SHARE * side_rows[side]
        )
        for side, counts in side_words.items()
    }

    # Counted over distinct labels, not operations: a salary's employer comes
    # back every month under one label or a few, while "VIR" or "CARTE" sits in
    # most of them. Counted over operations, the employer would read as common
    # and a rule could never reach the next month's reference.
    patterns.label_common_words = {}
    for side, distinct in side_labels.items():
        counts: dict[str, int] = defaultdict(int)
        for words in distinct:
            for word in words:
                counts[word] += 1
        patterns.label_common_words[side] = frozenset(
            w for w, n in counts.items()
            if n >= COMMON_WORD_MIN_COUNT and n > COMMON_WORD_SHARE * len(distinct)
        )

    pairing = _Pairing(
        master_key=master_key,
        decisions=load_decisions(session, user_uuid, master_key),
        patterns=patterns,
        savings=savings,
        cash=cash,
    )
    transfer_legs = _internal_transfer_legs(movements, pairing)
    questions: dict[str, int] = defaultdict(int)
    questions_amount: dict[str, Decimal] = defaultdict(Decimal)
    for index, leg in transfer_legs.items():
        if leg.asks:
            questions[movements[index].period] += 1
            questions_amount[movements[index].period] += movements[index].amount
    patterns.questions = dict(sorted(questions.items()))
    patterns.questions_amount = dict(sorted(questions_amount.items()))

    filing = _filing(session, user_uuid, master_key, accounts, patterns, movements, transfer_legs)
    # Drawn here, from every movement, never from the months a page loads.
    patterns.contribution_shapes = _taught(movements, filing)
    filing = filing._replace(validated=patterns.contribution_shapes)
    resolutions = [
        _filed(movements, transfer_legs, index, labels[index], filing) for index in range(len(movements))
    ]
    derived = recurring_series.derive(
        [
            _recurring_movement(index, movement, labels[index], transfer_legs.get(index), resolutions[index],
                                movement.account_bidx in savings, master_key)
            for index, movement in enumerate(movements)
            if not movement.adjustment
        ],
        load_recurring_decisions(session, user_uuid, master_key),
        {bidx: account.uuid for bidx, account in accounts.by_bidx.items()},
        master_key,
    )
    patterns.set_recurring(derived.recurring)
    patterns.recurring_questions = derived.questions
    # Read again once the recurring series are known: their members are
    # reviewed there, and only come back to be filed once refused.
    resolutions = [
        _filed(movements, transfer_legs, index, labels[index], filing) for index in range(len(movements))
    ]
    asking_groups = _asking_groups(
        movements, transfer_legs, labels, resolutions, filing.contributions, filing.threshold, filing.rules.separated,
    )
    heavy = [members for members in asking_groups if _heavy(movements, members, filing.contributions)]

    flow_questions: dict[str, int] = defaultdict(int)
    flow_open: dict[str, int] = defaultdict(int)
    flow_open_amount: dict[str, Decimal] = defaultdict(Decimal)
    for members in heavy:
        # Movements come sorted by day: the last one is the most recent.
        carrier = movements[members[-1]]
        patterns.flow_carriers[carrier.row.uuid] = FlowCarrier(
            len(members), sum((movements[i].amount for i in members), Decimal("0")),
        )
        flow_questions[carrier.period] += 1
        for index in members:
            flow_open[movements[index].period] += 1
            flow_open_amount[movements[index].period] += movements[index].amount
    patterns.flow_questions = dict(sorted(flow_questions.items()))
    patterns.flow_open = dict(sorted(flow_open.items()))
    patterns.flow_open_amount = dict(sorted(flow_open_amount.items()))

    # Sorted by day: an account's first movement seen is its earliest.
    for movement in movements:
        if movement.day is None or movement.adjustment:
            continue
        first, _ = patterns.coverage.get(movement.account_bidx, (movement.day, movement.day))
        patterns.coverage[movement.account_bidx] = (first, movement.day)
    # An account was open by its first operation, whatever date was given. None
    # stays None: only the user knows the day it opened, and the coverage notice
    # reads that day as where nothing can be missing.
    for bidx, (first, _) in patterns.coverage.items():
        account = accounts.by_bidx.get(bidx)
        if account is not None and account.opened_at is not None and account.opened_at > first:
            account.opened_at = first
            session.add(account)

    stored_patterns.write_patterns(session, user_bidx, source, patterns, master_key)
    return patterns


def _flow_groups(
    movements: list[_Movement],
    transfer_legs: dict[int, _TransferLeg],
    labels: dict[int, str | None],
    resolutions: list[Resolution],
    facing: dict[int, Match],
    threshold: Decimal,
    separated: frozenset[tuple[str, bool, str]],
    carriers: Collection[str] = frozenset(),
) -> list[list[int]]:
    """The labels only the user can type, each as its operations in date order:
    one group per account, direction and signature — those facing a deposit or
    a withdrawal apart, by investment account, and each operation of a
    separated label alone — heavy enough to ask, or carrying a question the
    rebuild asked all the same (`carriers`, the stored
    `TransferPatterns.flow_carriers`)."""
    return [
        members
        for members in _asking_groups(movements, transfer_legs, labels, resolutions, facing, threshold, separated)
        if _heavy(movements, members, facing) or movements[members[-1]].row.uuid in carriers
    ]


def _asking_groups(
    movements: list[_Movement],
    transfer_legs: dict[int, _TransferLeg],
    labels: dict[int, str | None],
    resolutions: list[Resolution],
    facing: dict[int, Match],
    threshold: Decimal,
    separated: frozenset[tuple[str, bool, str]],
) -> list[list[int]]:
    """The operations asking, by account, direction and signature. Those asked
    whether they are the deposit or withdrawal facing them group apart, by its
    investment account: their answer is a yes or a no, never a type. Each
    operation of a separated label asks alone."""
    groups: dict[tuple, list[int]] = defaultdict(list)
    for index, movement in enumerate(movements):
        label, leg, match = labels[index], transfer_legs.get(index), facing.get(index)
        if _asks_flow(movement, leg, label, resolutions[index], match, threshold):
            investment = match.contribution.account_id if _asks_deposit(movement, leg, label, resolutions[index], match) else None
            groups[_question_group(movement, label, investment, separated)].append(index)
    return list(groups.values())


def _question_group(
    movement: _Movement, label: str | None, investment: str | None, separated: frozenset[tuple[str, bool, str]],
) -> tuple[str, bool, str | None, str | None, str | None]:
    """What a flow question groups its operations by."""
    signature = label_signature(label)
    alone = movement.row.uuid if (movement.account_bidx, movement.is_credit, signature) in separated else None
    return movement.account_bidx, movement.is_credit, signature, investment, alone


def _heavy(movements: list[_Movement], members: list[int], facing: dict[int, Match]) -> bool:
    """Credits ask past a minimum; a debit asks on its own terms — facing a
    deposit, or past the user's threshold — whatever its label adds up to, and
    so does a credit facing a withdrawal."""
    if not movements[members[0]].is_credit or members[0] in facing:
        return True
    return sum((movements[i].amount for i in members), Decimal("0")) >= FLOW_QUESTION_MIN_AMOUNT


def _recurring_movement(
    index: int,
    movement: _Movement,
    label: str | None,
    leg: _TransferLeg | None,
    resolution: Resolution,
    regulated: bool,
    master_key: str,
) -> recurring_series.Movement:
    # The card payment's own date keeps a recurring payment's rhythm through the
    # zero to six days a bank takes to book it: read for the debits only.
    paid_on = None
    stored = movement.row.transaction_date_enc
    if stored and movement.is_final and not movement.is_credit:
        paid_on = date.fromisoformat(decrypt_data(stored, master_key))
    return recurring_series.Movement(
        index=index, uuid=movement.row.uuid, account=movement.account_bidx, period=movement.period,
        day=movement.day, paid_on=paid_on, amount=movement.amount, currency=movement.currency,
        is_credit=movement.is_credit, is_final=movement.is_final, label=label,
        leg=leg.status if leg else None, type=resolution.type, regulated=regulated,
        deposit=resolution.source is TypeSource.CONTRIBUTION, rule=resolution.rule_id,
    )


def _aggregate(
    movements: list[_Movement],
    transfer_legs: dict[int, _TransferLeg],
    selected: list[int],
    periods: list[str],
) -> _Totals:
    """The monthly totals of the `selected` movements."""
    # A pair counts once, and in full, as soon as one of its legs is selected:
    # filtered on one account, only one leg ever is.
    deducted = {i: leg for i, leg in transfer_legs.items() if leg.status in DEDUCTED}
    pairs = {min(i, deducted[i].other) for i in selected if i in deducted}
    reversals = {i for i in pairs if deducted[i].status in _CANCELLATIONS}
    transfers = pairs - reversals
    questions = {
        min(i, transfer_legs[i].other) for i in selected
        if i in transfer_legs and transfer_legs[i].status is BankTransferStatus.SUGGESTED
    }
    kept = [i for i in selected if i not in deducted and not movements[i].adjustment]

    # The currency the headline totals speak. Picking the most frequent one keeps
    # a stray foreign-currency movement from silently joining a euro total —
    # amounts arrive unconverted, with no exchange rate attached.
    counts: dict[str, int] = defaultdict(int)
    for index in kept:
        counts[movements[index].currency] += 1
    main_currency = max(counts, key=lambda c: counts[c]) if counts else "EUR"

    per_month = {p: {"in": Decimal("0"), "out": Decimal("0"), "nin": 0, "nout": 0} for p in periods}
    pending_in = pending_out = Decimal("0")
    pending_count = 0
    others: dict[str, dict[str, Decimal]] = defaultdict(
        lambda: {"in": Decimal("0"), "out": Decimal("0")}
    )

    for index in kept:
        movement = movements[index]
        if movement.currency != main_currency:
            others[movement.currency]["in" if movement.is_credit else "out"] += movement.amount
            continue
        if not movement.is_final:
            pending_count += 1
            if movement.is_credit:
                pending_in += movement.amount
            else:
                pending_out += movement.amount
            continue
        bucket = per_month[movement.period]
        if movement.is_credit:
            bucket["in"] += movement.amount
            bucket["nin"] += 1
        else:
            bucket["out"] += movement.amount
            bucket["nout"] += 1

    return _Totals(
        currency=main_currency,
        months=[
            BankFlowMonth(
                period=p,
                inflow=per_month[p]["in"],
                outflow=per_month[p]["out"],
                net=per_month[p]["in"] - per_month[p]["out"],
                inflow_count=int(per_month[p]["nin"]),
                outflow_count=int(per_month[p]["nout"]),
            )
            for p in periods
        ],
        pending_count=pending_count,
        pending_inflow=pending_in,
        pending_outflow=pending_out,
        transfers_count=len(transfers),
        transfers_amount=sum((movements[i].amount for i in transfers), Decimal("0")),
        questions_count=len(questions),
        reversals_count=len(reversals),
        reversals_amount=sum((movements[i].amount for i in reversals), Decimal("0")),
        other_currencies=[
            BankFlowCurrencyTotal(currency=c, inflow=v["in"], outflow=v["out"])
            for c, v in sorted(others.items())
        ],
    )


def compute_real_flows(
    session: Session,
    user_uuid: str,
    master_key: str,
    months: int = DEFAULT_MONTHS,
    exclude_internal_transfers: bool = True,
    today: date | None = None,
    account_id: str | None = None,
) -> BankFlowsResponse:
    """Aggregate what actually moved, month by month, over the last `months`.

    `account_id` narrows the totals to one account; transfers are still paired
    against all of them.
    """
    months = max(1, min(months, MAX_MONTHS))
    anchor = today or date.today()
    periods = _months_back(anchor, months)

    accounts = _user_accounts(session, user_uuid, master_key)
    scope = _scope(accounts, account_id, master_key)
    if not scope:
        return _empty(periods)

    pairing = _pairing(session, user_uuid, master_key, accounts) if exclude_internal_transfers else None
    movements, transfer_legs = _paired_movements(
        session, master_key, accounts.readable, periods, pairing,
    )
    window, in_scope = set(periods), set(scope)
    selected = [
        i for i, m in enumerate(movements) if m.period in window and m.account_bidx in in_scope
    ]
    totals = _aggregate(movements, transfer_legs, selected, periods)

    total_in = sum((m.inflow for m in totals.months), Decimal("0"))
    total_out = sum((m.outflow for m in totals.months), Decimal("0"))
    # Averaged over the months that actually carry data, not over the window:
    # dividing a three-month history by twelve reads as a 75 % drop in income.
    covered = sum(1 for m in totals.months if m.inflow_count or m.outflow_count) or 1

    return BankFlowsResponse(
        currency=totals.currency,
        months=totals.months,
        inflow=total_in,
        outflow=total_out,
        net=total_in - total_out,
        monthly_inflow=total_in / covered,
        monthly_outflow=total_out / covered,
        covered_months=covered,
        account_count=len(scope),
        # Named, not just counted: a total across several accounts is only
        # trustworthy once the reader can see which ones it is made of — and
        # which one is missing when the figures look too big.
        account_names=sorted(
            decrypt_data(accounts.by_bidx[bidx].name_enc, master_key) for bidx in scope
        ),
        internal_transfers_excluded=totals.transfers_count,
        internal_transfers_amount=totals.transfers_amount,
        reversals_excluded=totals.reversals_count,
        reversals_amount=totals.reversals_amount,
        pending_count=totals.pending_count,
        pending_inflow=totals.pending_inflow,
        pending_outflow=totals.pending_outflow,
        other_currencies=totals.other_currencies,
    )


def _filed(
    movements: list[_Movement],
    transfer_legs: dict[int, _TransferLeg],
    index: int,
    label: str | None,
    filing: _Filing,
) -> Resolution:
    """How one operation counts: the single reading every view of the
    operations shares."""
    movement = movements[index]
    leg = transfer_legs.get(index)
    savings_legs = _savings_legs(movement, movements[leg.other], filing) if leg else 0
    override = movement.row.type_override_enc
    rule = filing.rules.reach(
        movement.account_bidx, movement.is_credit, label,
        filing.patterns.label_common(movement.account_bidx, movement.is_credit),
    )
    match = filing.contributions.get(index)
    resolution = resolve_type(
        movement.is_credit,
        leg.status if leg else None,
        savings_legs,
        CashflowType(decrypt_data(override, filing.master_key)) if override else None,
        (rule.uuid, rule.type) if rule else None,
        # A suggested pair holds its question: the deposit is only shown beside it.
        # A yes vouches for its label, unless the user separated it.
        contributed=(
            leg is None and match is not None and match.exact
            and (
                index in filing.confirmed
                or movement.row.label_signature_bidx is not None and _deposit_shape(movement, match) in filing.validated
                and not filing.rules.separates(movement.account_bidx, movement.is_credit, label_signature(label))
            )
        ),
        recurring=filing.patterns.held_by_recurring(movement.row.uuid),
        adjustment=movement.adjustment,
    )
    if not movement.is_credit and movement.account_bidx in filing.cash:
        return replace(resolution, silent=True)
    return resolution


def _savings_legs(movement: _Movement, other: _Movement, filing: _Filing) -> int:
    return (movement.account_bidx in filing.savings) + (other.account_bidx in filing.savings)


def _asks_flow(
    movement: _Movement,
    leg: _TransferLeg | None,
    label: str | None,
    resolution: Resolution,
    facing: Match | None,
    threshold: Decimal,
) -> bool:
    """Whether only the user can say how this operation counts: nothing pairs
    or types it, and the user can actually answer (docs/bank-sorting.md).

    A credit always can: only they know a friend paid them back. A debit when
    something faces it — a deposit or a withdrawal they declared — or past the
    user's threshold: with all their savings and investment accounts linked, a
    debit nothing faces is spending, and the threshold is how far the user
    wants to check that (an account they forgot, a PEA opened elsewhere). A
    suggested pair keeps its own question until the user settles it.

    A deposit on the very day asks even past a rule or a recurring payment: the
    rule speaks for a label, one label may go to the investment account one day
    and anywhere the next, and a monthly transfer to it keeps a rhythm. And past
    a type given by hand, but an investment: the deposit was often imported
    after, and a no keeps that type.
    """
    if resolution.silent or not movement.is_final or leg is not None or label_signature(label) is None:
        return False
    if resolution.source in (TypeSource.RULE, TypeSource.RECURRING):
        return facing is not None and facing.exact
    if resolution.source is TypeSource.OVERRIDE:
        return facing is not None and facing.exact and resolution.type is not CashflowType.INVESTMENT
    if resolution.source is not TypeSource.DEFAULT:
        return False
    return movement.is_credit or facing is not None or movement.amount >= threshold


def _asks_deposit(
    movement: _Movement, leg: _TransferLeg | None, label: str | None, resolution: Resolution, facing: Match | None,
) -> bool:
    """Whether the operation asks if it is the deposit or withdrawal facing it,
    yes or no, in place of a type."""
    return facing is not None and _asks_flow(movement, leg, label, resolution, facing, Decimal("0"))


def is_interest(movement: _Movement, leg: _TransferLeg | None, resolution: Resolution, filing: _Filing) -> bool:
    """R46: on a regulated savings account money only comes from its holder,
    so a credit nothing pairs there is the bank's interest. Typed as anything
    but income, the user has said what it is."""
    return (
        movement.is_credit and movement.is_final and leg is None and not movement.adjustment
        and movement.account_bidx in filing.regulated and resolution.type is CashflowType.INCOME
    )


def _item_builder(
    movements: list[_Movement],
    transfer_legs: dict[int, _TransferLeg],
    accounts: _Accounts,
    filing: _Filing,
):
    master_key = filing.master_key
    names = {
        bidx: decrypt_data(account.name_enc, master_key)
        for bidx, account in accounts.by_bidx.items()
    }

    def item(index: int) -> BankTransactionItem:
        movement = movements[index]
        leg = transfer_legs.get(index)
        counterpart = movements[leg.other] if leg else None
        row = movement.row
        label = _label(movement, master_key)
        resolution = _filed(movements, transfer_legs, index, label, filing)
        settles = filing.patterns.flow_carriers.get(row.uuid)
        asks = settles is not None and _asks_flow(
            movement, leg, label, resolution, filing.contributions.get(index), filing.threshold
        )
        stored, member = filing.patterns.recurring_of(row.uuid) or (None, None)
        offered = counterpart if leg and leg.status is BankTransferStatus.SUGGESTED else None
        return BankTransactionItem(
            id=row.uuid,
            account_id=accounts.by_bidx[movement.account_bidx].uuid,
            account_name=names[movement.account_bidx],
            operation_date=movement.day,
            amount=movement.amount,
            currency=movement.currency,
            is_credit=movement.is_credit,
            is_pending=not movement.is_final,
            label=label,
            transfer_account_id=(
                accounts.by_bidx[counterpart.account_bidx].uuid if counterpart else None
            ),
            transfer_account_name=names[counterpart.account_bidx] if counterpart else None,
            transfer_id=counterpart.row.uuid if counterpart else None,
            transfer_status=leg.status if leg else None,
            transfer_label=_label(offered, master_key) if offered else None,
            transfer_date=offered.day if offered else None,
            together_type=pair_type(_savings_legs(movement, offered, filing)) if offered else None,
            transfer_alternatives=[
                BankTransferAlternative(
                    id=movements[other].row.uuid, account_name=names[movements[other].account_bidx],
                    day=movements[other].day, label=_label(movements[other], master_key),
                )
                for other in (leg.alternatives if leg else ())
            ],
            cashflow_type=resolution.type,
            type_source=resolution.source,
            type_rule_id=resolution.rule_id,
            flow_question=BankFlowQuestion(
                choices=CREDIT_CHOICES if movement.is_credit else DEBIT_CHOICES,
                operation_count=settles.count,
                amount=settles.amount,
            ) if asks else None,
            asks_contribution=_asks_deposit(movement, leg, label, resolution, filing.contributions.get(index)),
            contribution=_contribution_item(filing.contributions.get(index)),
            recurring=BankRecurringTag(
                id=stored.decision, key=stored.key, direction=RecurringDirection(stored.direction), name=stored.name,
                cadence=stored.cadence, role=member.role, state=stored.state,
            ) if stored is not None and stored.counted else None,
            recurring_question=(
                _recurring_question(stored)
                if stored is not None and stored.question and stored.carrier == row.uuid else None
            ),
            origin=movement.origin,
            deletable=_deletable(movement, accounts),
            label_separated=filing.rules.separates(movement.account_bidx, movement.is_credit, label_signature(label)),
            is_interest=is_interest(movement, leg, resolution, filing),
        )

    return item


def _deletable(movement: _Movement, accounts: _Accounts) -> bool:
    """Any operation of an account no bank feeds; on a linked one, only those
    imported before the bank's own history — the bank would send the rest back."""
    if movement.account_bidx not in accounts.bank_from:
        return True
    starts = accounts.bank_from[movement.account_bidx]
    return starts is None or (movement.day is not None and movement.day < starts)


def _recurring_question(stored: stored_patterns.StoredRecurring) -> BankRecurringQuestion:
    return BankRecurringQuestion(
        direction=RecurringDirection(stored.direction),
        cadence=stored.cadence,
        amount=stored.amount,
        variable=stored.variable,
        occurrence_count=recurring_series.occurrence_count(stored),
        since=stored.first,
        annual_estimate=recurring_series.annual_estimate(stored),
        renamed_from=[before for _, before, _ in stored.renamed],
    )


def _contribution_item(match: Match | None) -> BankContributionMatch | None:
    """The declared movement to show: the evidence that typed the operation, or
    a nearby deposit the user may answer the question with."""
    if match is None:
        return None
    return BankContributionMatch(
        id=match.contribution.ref,
        account_name=match.contribution.account_name,
        day=match.contribution.day,
        amount=match.contribution.amount,
        is_deposit=match.contribution.is_deposit,
        exact=match.exact,
    )


def list_month_transactions(
    session: Session,
    user_uuid: str,
    master_key: str,
    period: str,
    account_id: str | None = None,
) -> BankTransactionsResponse:
    """Every operation of one "YYYY-MM" month, newest first, with the month's
    totals computed exactly as `compute_real_flows` computes that month.

    Nothing is dropped from the list: an internal transfer, a pending operation
    or a foreign-currency one is flagged rather than hidden, so the list always
    adds up to what the bank app shows.
    """
    accounts = _user_accounts(session, user_uuid, master_key)
    scope = _scope(accounts, account_id, master_key)
    if not scope:
        return _empty_month(period)

    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements, transfer_legs = _paired_movements(session, master_key, accounts.readable, [period], pairing)
    in_scope = set(scope)
    selected = [
        i for i, m in enumerate(movements) if m.period == period and m.account_bidx in in_scope
    ]
    totals = _aggregate(movements, transfer_legs, selected, [period])
    [month] = totals.months

    item = _item_builder(
        movements, transfer_legs, accounts, _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs),
    )
    transactions = [item(i) for i in reversed(selected)]

    return BankTransactionsResponse(
        period=period,
        currency=totals.currency,
        inflow=month.inflow,
        outflow=month.outflow,
        net=month.net,
        internal_transfers_excluded=totals.transfers_count,
        internal_transfers_amount=totals.transfers_amount,
        transfer_questions=totals.questions_count + sum(1 for tx in transactions if tx.flow_question),
        reversals_excluded=totals.reversals_count,
        reversals_amount=totals.reversals_amount,
        pending_count=totals.pending_count,
        pending_inflow=totals.pending_inflow,
        pending_outflow=totals.pending_outflow,
        other_currencies=totals.other_currencies,
        transactions=transactions,
    )


def list_operations(
    session: Session,
    user_uuid: str,
    master_key: str,
    periods: list[str],
    account_id: str | None = None,
) -> list[BankTransactionItem]:
    """Every operation of several "YYYY-MM" months, newest first, typed and
    flagged as `list_month_transactions` types and flags one month's.

    One pairing for the whole window, for readers that search across months
    rather than page through them.
    """
    accounts = _user_accounts(session, user_uuid, master_key)
    scope = _scope(accounts, account_id, master_key)
    if not scope or not periods:
        return []

    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements, transfer_legs = _paired_movements(session, master_key, accounts.readable, periods, pairing)
    window, in_scope = set(periods), set(scope)
    selected = [
        i for i, m in enumerate(movements) if m.period in window and m.account_bidx in in_scope
    ]
    item = _item_builder(
        movements, transfer_legs, accounts, _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs),
    )
    items = [item(i) for i in selected]
    return sorted(items, key=lambda tx: tx.operation_date or date.min, reverse=True)


def question_threshold_preview(session: Session, user_uuid: str, master_key: str) -> BankQuestionThreshold:
    """The debits a threshold would ask about, for the setting to show what
    moving it costs before the user commits to it."""
    accounts = _user_accounts(session, user_uuid, master_key)
    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements = _load_movements(session, master_key, accounts.readable, None)
    transfer_legs = _internal_transfer_legs(movements, pairing)
    filing = _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs)
    amounts = [
        movement.amount
        for index, movement in enumerate(movements)
        if not movement.is_credit
        and movement.currency == BASE_CURRENCY
        and index not in filing.contributions
        and _asks_flow(
            movement, transfer_legs.get(index), _label(movement, master_key),
            _filed(movements, transfer_legs, index, _label(movement, master_key), filing), None, Decimal("0"),
        )
    ]
    return BankQuestionThreshold(threshold=filing.threshold, amounts=sorted(amounts, reverse=True))


def review_queue(
    session: Session, user_uuid: str, master_key: str, year: int | None = None
) -> BankReviewQueue:
    """Every question left to the user across the history: an operation facing
    a deposit first, then the one an answer moves most money with. A recurring
    payment or income to confirm is asked in the Récurrent tab only, and merely
    counted here: an answer moves no total.

    Read over the whole history in one pass, as the questions were counted:
    building each carrier from its own month would load a month per question.
    """
    accounts = _user_accounts(session, user_uuid, master_key)
    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements = _load_movements(session, master_key, accounts.readable, None)
    transfer_legs = _internal_transfer_legs(movements, pairing)
    filing = _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs)
    item = _item_builder(movements, transfer_legs, accounts, filing)
    # Hidden from the list only: still matched, so an account added since faces them.
    hidden = {row.contribution_ref_bidx for row in hidden_contributions(session, hash_index(user_uuid, master_key))}

    questions: list[BankReviewItem] = []
    for index, movement in enumerate(movements):
        leg = transfer_legs.get(index)
        carrier = pairing.patterns.flow_carriers.get(movement.row.uuid)
        if carrier is not None:
            built = item(index)
            if built.flow_question:
                # The key _asking_groups grouped it by: the next carrier of the group keeps it.
                investment = filing.contributions[index].contribution.account_id if built.asks_contribution else None
                group = json.dumps(_question_group(movement, built.label, investment, filing.rules.separated))
                questions.append(BankReviewItem(
                    kind=BankReviewKind.FLOW, group=hash_index(group, master_key), transaction=built,
                    amount=carrier.amount, operation_count=carrier.count,
                ))
        elif leg is not None and leg.asks:
            built = item(index)
            questions.append(BankReviewItem(
                kind=BankReviewKind.TRANSFER, group=built.id, transaction=built, amount=movement.amount,
                operation_count=2,
            ))

    years: dict[int, BankReviewYear] = {}
    for question in questions:
        day = question.transaction.operation_date
        if day is None:
            continue
        entry = years.setdefault(day.year, BankReviewYear(year=day.year, amount=Decimal("0"), count=0))
        entry.amount += question.amount
        entry.count += 1
    if year is not None:
        questions = [q for q in questions if q.transaction.operation_date and q.transaction.operation_date.year == year]
    # A yes teaches its shape and settles the next operations of it: those first.
    questions.sort(key=lambda q: (
        not q.transaction.asks_contribution, -q.amount, -(q.transaction.operation_date or date.min).toordinal(),
    ))
    return BankReviewQueue(
        total_amount=sum((q.amount for q in questions), Decimal("0")),
        total_count=len(questions),
        recurring_count=sum(1 for stored in pairing.patterns.recurring if stored.question),
        years=sorted(years.values(), key=lambda entry: -entry.year),
        questions=questions,
        unfaced=[
            BankUnfacedContribution(
                id=c.ref, day=c.day, account_name=c.account_name, amount=c.amount, is_deposit=c.is_deposit,
            )
            for c in reversed(_unfaced(movements, transfer_legs, filing))
            if (year is None or c.day.year == year) and hash_index(c.ref, master_key) not in hidden
        ],
    )


def _unfaced(
    movements: list[_Movement], transfer_legs: dict[int, _TransferLeg], filing: _Filing,
) -> list[Contribution]:
    """The declared deposits and withdrawals the user is shown nowhere else.

    A contribution is shown when an operation facing it is settled by it, asks
    whether it is it — a suggested pair asks too, the deposit beside it — or is
    already counted as investment, by a type or a rule. Facing an operation
    that asks nothing about it (a rule, a recurring payment or a hand-given
    type) or one the user said no to, it is listed: nothing covers it unsaid.
    """
    shown: set[str] = set()
    for index, match in filing.contributions.items():
        movement, leg = movements[index], transfer_legs.get(index)
        label = _label(movement, filing.master_key)
        resolution = _filed(movements, transfer_legs, index, label, filing)
        if (
            resolution.type is CashflowType.INVESTMENT
            or leg is not None
            or _asks_deposit(movement, leg, label, resolution, match)
        ):
            shown.add(match.contribution.ref)
    days = [movement.day for movement in movements if _may_face(movement)]
    if not days:
        return []
    return unfaced(filing.declared, shown, min(days), max(days))


def list_transfer_counterparts(
    session: Session,
    user_uuid: str,
    master_key: str,
    transaction_id: str,
) -> list[BankTransactionItem]:
    """The movements a user may bind to this one by hand, nearest first.

    Opposite direction, same amount and currency, on any readable account — the
    same account for a cancellation — within MAX_DECISION_DAYS. Each comes as
    the list shows it, current pairing included, so a candidate already claimed
    by another pair says so.
    """
    accounts = _user_accounts(session, user_uuid, master_key)
    row = session.get(BankTransaction, transaction_id)
    if row is None or row.account_id_bidx not in accounts.readable:
        raise TransactionNotFoundError(transaction_id)
    day = row_date(row, master_key)
    if day is None:
        return []

    period = f"{day.year:04d}-{day.month:02d}"
    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements, transfer_legs = _paired_movements(session, master_key, accounts.readable, [period], pairing)
    [origin] = [m for m in movements if m.row.uuid == transaction_id]
    matches = sorted(
        (
            (abs((m.day - day).days), i)
            for i, m in enumerate(movements)
            if m.row.uuid != transaction_id
            and m.day is not None
            and m.is_credit != origin.is_credit
            and m.amount == origin.amount
            and m.currency == origin.currency
            and abs((m.day - day).days) <= MAX_DECISION_DAYS
        ),
    )
    item = _item_builder(
        movements, transfer_legs, accounts, _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs),
    )
    return [item(i) for _, i in matches]


def list_entry_counterparts(
    session: Session,
    user_uuid: str,
    master_key: str,
    account_id: str,
    day: date,
    amount: Decimal,
    editing: str | None = None,
) -> list[BankTransactionItem]:
    """The movements an entry about to be typed on `account_id` could pair with,
    nearest first: on another account, in the other direction, of the very
    amount and currency, within the pairing's tolerance (R15). One a trusted
    pair already holds is left out (R56), unless it holds it with `editing`,
    the entry being typed again."""
    accounts = _user_accounts(session, user_uuid, master_key)
    bidx = hash_index(account_id, master_key)
    account = accounts.by_bidx.get(bidx)
    if account is None:
        raise UnknownAccountError(account_id)
    currency = decrypt_data(account.currency_enc, master_key) if account.currency_enc else BASE_CURRENCY
    is_credit = amount > 0
    if not amount or not any(other != bidx for other in accounts.readable):
        return []

    periods = sorted({f"{d:%Y-%m}" for d in (day - timedelta(days=_TRANSFER_MAX_CALENDAR_DAYS), day,
                                               day + timedelta(days=_TRANSFER_MAX_CALENDAR_DAYS))})
    pairing = _pairing(session, user_uuid, master_key, accounts)
    # Every account, the entry's own included: a pair is only known with both legs.
    movements, transfer_legs = _paired_movements(session, master_key, accounts.readable, periods, pairing)
    matches = sorted(
        (banking_days_between(day, m.day), abs((m.day - day).days), i)
        for i, m in enumerate(movements)
        if m.day is not None
        and m.account_bidx != bidx
        and not m.adjustment
        and m.is_credit != is_credit
        and m.amount == abs(amount)
        and m.currency == currency
        and abs((m.day - day).days) <= _TRANSFER_MAX_CALENDAR_DAYS
        and banking_days_between(day, m.day) <= TRANSFER_TOLERANCE_BANKING_DAYS
        and (
            i not in transfer_legs or transfer_legs[i].status is BankTransferStatus.SUGGESTED
            or movements[transfer_legs[i].other].row.uuid == editing
        )
    )
    item = _item_builder(
        movements, transfer_legs, accounts, _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs),
    )
    return [item(i) for *_, i in matches]


def file_entry(
    session: Session,
    user_uuid: str,
    master_key: str,
    account_id: str,
    entry_id: str,
    entry: BankEntryCreate,
) -> None:
    """File an entry just typed, as the user said (R56): bound to the movement it
    pairs with, or given its type. A type says it pairs with nothing, so the
    movements it could have paired with are told apart from it too: a pair the
    user already answered is not offered again. Raises `DecisionError`."""
    if entry.transfer_with is not None:
        record_decision(
            session, user_uuid, master_key, entry_id, entry.transfer_with, BankTransferDecisionKind.TRANSFER,
        )
        return
    if entry.type is None:
        return
    for other in list_entry_counterparts(session, user_uuid, master_key, account_id, entry.day, entry.amount):
        record_decision(session, user_uuid, master_key, entry_id, other.id, BankTransferDecisionKind.NOT_TRANSFER)
    set_transaction_type(session, user_uuid, master_key, entry_id, entry.type, TypeScope.OPERATION, [])


def list_flow_group(
    session: Session,
    user_uuid: str,
    master_key: str,
    transaction_id: str,
) -> list[BankTransactionItem]:
    """The operations one answer to a flow question would type, newest first.

    Exactly the operations its count is made of (`_flow_groups`), so what the
    list shows and what the question claims can never disagree. Read over the
    whole history, as the questions are counted: the group spans every month.
    Empty when the operation carries no question — an answered label types
    nothing more.
    """
    accounts = _user_accounts(session, user_uuid, master_key)
    _readable_row(session, accounts, transaction_id)
    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements = _load_movements(session, master_key, accounts.readable, None)
    transfer_legs = _internal_transfer_legs(movements, pairing)
    filing = _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs)
    labels = {index: _label(movement, master_key) for index, movement in enumerate(movements)}
    resolutions = [
        _filed(movements, transfer_legs, index, labels[index], filing) for index in range(len(movements))
    ]

    groups = _flow_groups(
        movements, transfer_legs, labels, resolutions, filing.contributions, filing.threshold, filing.rules.separated,
        pairing.patterns.flow_carriers,
    )
    members = next(
        (group for group in groups if any(movements[i].row.uuid == transaction_id for i in group)),
        [],
    )
    item = _item_builder(movements, transfer_legs, accounts, filing)
    return [item(i) for i in reversed(members)]


def set_transaction_type(
    session: Session,
    user_uuid: str,
    master_key: str,
    transaction_id: str,
    kind: CashflowType,
    scope: TypeScope,
    also: Collection[str] = (),
) -> BankTransactionTypeResult:
    """Type one operation, the others the user ticked beside it, or write the
    rule of its label for every operation reading like it on its account and
    direction.

    A rule drops the operation's own override, so the rule is what types it
    from then on — correcting the rule later corrects it too. A type given by
    hand withdraws the yes the operation held to a declared deposit. Ticked
    operations are typed one by one, as many answers would: nothing is
    learned for the operations to come (docs/bank-sorting.md).
    """
    accounts = _user_accounts(session, user_uuid, master_key)
    row = _readable_row(session, accounts, transaction_id)
    current = _transaction_item(session, user_uuid, master_key, accounts, row)
    if current.transfer_status not in (None, BankTransferStatus.SUGGESTED):
        raise PairedOperationError(transaction_id)

    if scope is TypeScope.OPERATION:
        ticked = [row, *_ticked_beside(session, user_uuid, master_key, accounts, row, also)]
        now = datetime.now(timezone.utc)
        for typed in ticked:
            typed.type_override_enc = encrypt_data(kind.value, master_key)
            typed.type_override_at = now
            session.add(typed)
        drop_yes(
            session, hash_index(user_uuid, master_key), [hash_index(typed.uuid, master_key) for typed in ticked],
            master_key,
        )
        session.commit()
        return BankTransactionTypeResult(
            transaction=_transaction_item(session, user_uuid, master_key, accounts, row), covered_count=len(ticked),
        )

    signature = label_signature(current.label)
    if signature is None:
        raise LabelRequiredError(transaction_id)
    if current.label_separated:
        raise SeparatedLabelError(transaction_id)
    row.type_override_enc = None
    row.type_override_at = None
    session.add(row)
    rule = save_rule(
        session, user_uuid, master_key, accounts.by_bidx[row.account_id_bidx].uuid, current.is_credit, current.label, kind,
    )
    covered = sum(
        1 for _, _, resolution in _typed_history(session, user_uuid, master_key, accounts)
        if resolution.rule_id == rule.uuid
    )
    return BankTransactionTypeResult(
        transaction=_transaction_item(session, user_uuid, master_key, accounts, row), covered_count=covered,
    )


def _ticked_beside(
    session: Session,
    user_uuid: str,
    master_key: str,
    accounts: _Accounts,
    row: BankTransaction,
    also: Collection[str],
) -> list[BankTransaction]:
    """The other operations ticked with `row`, each checked as `row` was."""
    others = [_readable_row(session, accounts, other) for other in dict.fromkeys(also) if other != row.uuid]
    if not others:
        return []
    direction = decrypt_data(row.credit_debit_enc, master_key)
    for other in others:
        if other.account_id_bidx != row.account_id_bidx or decrypt_data(other.credit_debit_enc, master_key) != direction:
            raise OutsideLabelError(other.uuid)
    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements = _load_movements(session, master_key, accounts.readable, None)
    paired = {
        movements[index].row.uuid
        for index, leg in _internal_transfer_legs(movements, pairing).items()
        if leg.status is not BankTransferStatus.SUGGESTED
    }
    for other in others:
        if other.uuid in paired:
            raise PairedOperationError(other.uuid)
    return others


def clear_transaction_type(
    session: Session, user_uuid: str, master_key: str, transaction_id: str
) -> BankTransactionItem:
    """Drop what the user forced on this one operation."""
    accounts = _user_accounts(session, user_uuid, master_key)
    row = _readable_row(session, accounts, transaction_id)
    row.type_override_enc = None
    row.type_override_at = None
    session.add(row)
    session.commit()
    return _transaction_item(session, user_uuid, master_key, accounts, row)


def list_type_rules(session: Session, user_uuid: str, master_key: str) -> list[BankTypeRuleItem]:
    """Every rule of the user, with the operations it types across the history."""
    accounts = _user_accounts(session, user_uuid, master_key)
    rules = load_rules(session, user_uuid, master_key)
    counts: dict[str, int] = defaultdict(int)
    labels: dict[str, str | None] = {}
    for _, label, resolution in _typed_history(session, user_uuid, master_key, accounts):
        if resolution.rule_id is not None:
            counts[resolution.rule_id] += 1
            labels[resolution.rule_id] = label
    items = []
    for rule in rules.all():
        account = accounts.by_bidx.get(rule.account_bidx) if rule.account_bidx else None
        # A rule of a deleted account types nothing and names no account.
        if rule.account_bidx is not None and account is None:
            continue
        items.append(_rule_item(rule, account, counts[rule.uuid], labels.get(rule.uuid), master_key))
    return sorted(items, key=lambda item: (-item.operation_count, item.signature))


def _rule_item(
    rule: TypeRule, account: BankAccount | None, count: int, label: str | None, master_key: str,
) -> BankTypeRuleItem:
    return BankTypeRuleItem(
        id=rule.uuid,
        account_id=account.uuid if account else None,
        account_name=decrypt_data(account.name_enc, master_key) if account else None,
        is_credit=rule.is_credit,
        signature=rule.signature,
        match=rule.match,
        label=label,
        type=rule.type,
        operation_count=count,
        created_at=rule.created_at,
    )


def _label_side(
    session: Session, accounts: _Accounts, transaction_id: str, master_key: str,
) -> tuple[BankTransaction, tuple[str, bool, str]]:
    """An operation, and the label it is one of: its account, direction and
    signature. A label without a letter or a digit is no label to separate."""
    row = _readable_row(session, accounts, transaction_id)
    signature = label_signature(decrypt_data(row.remittance_enc, master_key) if row.remittance_enc else None)
    if signature is None:
        raise LabelRequiredError(transaction_id)
    return row, (row.account_id_bidx, decrypt_data(row.credit_debit_enc, master_key) == CREDIT, signature)


def separation_preview(
    session: Session, user_uuid: str, master_key: str, transaction_id: str,
) -> BankLabelSeparationPreview:
    """What separating this operation's label would withdraw, nothing written:
    the rule given from an answer on the label, which goes, and the operations
    of the label a nearby label's rule types, which it no longer would."""
    accounts = _user_accounts(session, user_uuid, master_key)
    _, side = _label_side(session, accounts, transaction_id, master_key)
    rules = load_rules(session, user_uuid, master_key)
    own = rules.exact.get(side)
    answered = {rule.uuid for rule in rules.exact.values()}
    counts: dict[str, int] = defaultdict(int)
    labels: dict[str, str | None] = {}
    operations = nearby = 0
    for movement, label, resolution in _typed_history(session, user_uuid, master_key, accounts):
        if resolution.rule_id is not None:
            counts[resolution.rule_id] += 1
            labels[resolution.rule_id] = label
        if movement.adjustment or (movement.account_bidx, movement.is_credit, label_signature(label)) != side:
            continue
        operations += 1
        if resolution.rule_id in answered and resolution.rule_id != (own.uuid if own else None):
            nearby += 1
    return BankLabelSeparationPreview(
        separated=side in rules.separated,
        operation_count=operations,
        rule=_rule_item(own, accounts.by_bidx.get(side[0]), counts[own.uuid], labels.get(own.uuid), master_key)
        if own else None,
        nearby_count=nearby,
    )


def separate_label(
    session: Session, user_uuid: str, master_key: str, transaction_id: str,
) -> BankLabelSeparationItem:
    """Separate this operation's label on its account and direction: each of
    its operations asks alone from then on, and the rule given from an answer
    on it goes. Separating it again changes nothing."""
    accounts = _user_accounts(session, user_uuid, master_key)
    _, (account_bidx, is_credit, signature) = _label_side(session, accounts, transaction_id, master_key)
    account_id = accounts.by_bidx[account_bidx].uuid
    drop_label_rule(session, user_uuid, master_key, account_id, is_credit, signature)
    saved = save_separation(session, user_uuid, master_key, account_id, is_credit, signature)
    session.commit()
    return next(item for item in list_label_separations(session, user_uuid, master_key) if item.id == saved.uuid)


def list_label_separations(session: Session, user_uuid: str, master_key: str) -> list[BankLabelSeparationItem]:
    """Every label the user separated, with its operations across the history."""
    accounts = _user_accounts(session, user_uuid, master_key)
    separations = [s for s in load_separations(session, user_uuid, master_key) if s.account_bidx in accounts.by_bidx]
    keys = {separation.key for separation in separations}
    counts: dict[tuple[str, bool, str], int] = defaultdict(int)
    labels: dict[tuple[str, bool, str], str | None] = {}
    # Sorted by day: the last label seen is the most recent.
    for movement in _load_movements(session, master_key, accounts.readable, None):
        if movement.adjustment:
            continue
        label = _label(movement, master_key)
        key = (movement.account_bidx, movement.is_credit, label_signature(label))
        if key in keys:
            counts[key] += 1
            labels[key] = label
    items = [
        BankLabelSeparationItem(
            id=separation.uuid,
            account_id=separation.account_id,
            account_name=decrypt_data(accounts.by_bidx[separation.account_bidx].name_enc, master_key),
            is_credit=separation.is_credit,
            signature=separation.signature,
            label=labels.get(separation.key),
            operation_count=counts[separation.key],
            created_at=separation.created_at,
        )
        for separation in separations
    ]
    return sorted(items, key=lambda item: (-item.operation_count, item.signature))


class RuleAccountNotFoundError(LookupError):
    """A rule written for an account the user does not have."""


PREVIEW_OPERATIONS = 50


@dataclass
class _RuleReach:
    """What a rule written by hand would do to the history, nothing written."""
    candidate: TypeRule
    names: dict[str, str]
    # Typed by the rule, with how each counts until now.
    touched: list[tuple[_Movement, str | None, CashflowType]]
    # Chosen by hand as another type: the choice holds, unless the user hands
    # them to the rule.
    overridden: list[tuple[_Movement, str | None, CashflowType]]
    # The rules it takes operations from, and those that keep theirs, by id.
    taken: dict[str, int]
    yielded: dict[str, int]
    # Kept by a pair, a deposit, or a choice by hand of the rule's own type.
    kept: dict[TypeSource, int]
    side: int
    rules: dict[str, TypeRule]
    labels: dict[str, str | None]
    # The confirmed recurring payments or income whose latest operation it
    # would type otherwise: they would no longer count as fixed.
    recurring: list[str]


def _rule_reach(
    session: Session, user_uuid: str, master_key: str, rule: BankTypeRuleWrite, replacing: str | None
) -> _RuleReach:
    accounts = _user_accounts(session, user_uuid, master_key)
    account_bidx = _rule_account_bidx(accounts, rule.account_id, master_key)
    candidate = TypeRule(
        uuid="", account_bidx=account_bidx, is_credit=rule.is_credit, signature=written_pattern(rule.text),
        words=frozenset(), type=rule.type, created_at=datetime.now(timezone.utc), match=rule.match,
    )
    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements = _load_movements(session, master_key, accounts.readable, None)
    transfer_legs = _internal_transfer_legs(movements, pairing)
    filing = _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs)
    # The rule edited, and the same rule written before: saving replaces both.
    replaced = filing.rules.same_as(candidate) | ({replacing} if replacing else set())
    simulated = filing.rules.replaced(candidate, without=frozenset(replaced))
    reach = _RuleReach(
        candidate=candidate,
        names={bidx: decrypt_data(account.name_enc, master_key) for bidx, account in accounts.by_bidx.items()},
        touched=[], overridden=[], taken=defaultdict(int), yielded=defaultdict(int), kept=defaultdict(int), side=0,
        rules={known.uuid: known for known in filing.rules.all()}, labels={}, recurring=[],
    )
    for index, movement in enumerate(movements):
        if movement.adjustment or movement.is_credit != rule.is_credit:
            continue
        if account_bidx is not None and movement.account_bidx != account_bidx:
            continue
        reach.side += 1
        label = _label(movement, master_key)
        if not candidate.matches(fold_text(label)):
            continue
        resolution = _filed(movements, transfer_legs, index, label, filing)
        if resolution.rule_id is not None:
            reach.labels[resolution.rule_id] = label
        if resolution.source in (TypeSource.PAIR, TypeSource.CONTRIBUTION, TypeSource.ADJUSTMENT):
            reach.kept[resolution.source] += 1
            continue
        reached = simulated.reach(
            movement.account_bidx, movement.is_credit, label,
            filing.patterns.label_common(movement.account_bidx, movement.is_credit),
        )
        if resolution.source is TypeSource.OVERRIDE:
            # Only a choice the rule would have made otherwise is worth saying.
            if reached is candidate and resolution.type is not rule.type:
                reach.overridden.append((movement, label, resolution.type))
            else:
                reach.kept[TypeSource.OVERRIDE] += 1
        elif reached is not candidate:
            reach.yielded[reached.uuid] += 1
            reach.labels.setdefault(reached.uuid, label)
        else:
            reach.touched.append((movement, label, resolution.type))
            if resolution.source is TypeSource.RULE and resolution.rule_id not in replaced:
                reach.taken[resolution.rule_id] += 1
    newest_first = lambda found: found[0].day or date.min  # noqa: E731
    reach.touched.sort(key=newest_first, reverse=True)
    reach.overridden.sort(key=newest_first, reverse=True)
    typed = {movement.row.uuid for movement, _, _ in reach.touched}
    reach.recurring = [
        stored.name for stored in filing.patterns.recurring
        if stored.counted and stored.retyped is None and stored.kind is not rule.type
        and (latest := stored.latest_paid) is not None and latest.uuid in typed
    ]
    return reach


def preview_rule(
    session: Session, user_uuid: str, master_key: str, rule: BankTypeRuleWrite, replacing: str | None = None
) -> BankTypeRulePreview:
    """What a rule written by hand would type, nothing written: the operations
    it would count, the rules it takes them from, and those it reaches that
    something stronger keeps — a pair, a deposit, a more precise rule, a choice
    made by hand."""
    reach = _rule_reach(session, user_uuid, master_key, rule, replacing)

    def operations(found: list[tuple[_Movement, str | None, CashflowType]]) -> list[BankRulePreviewOperation]:
        return [
            BankRulePreviewOperation(
                id=movement.row.uuid, operation_date=movement.day, label=label, amount=movement.amount,
                currency=movement.currency, is_credit=movement.is_credit,
                account_name=reach.names.get(movement.account_bidx, ""), cashflow_type=kind,
            )
            for movement, label, kind in found[:PREVIEW_OPERATIONS]
        ]

    def rules(counts: dict[str, int]) -> list[BankRulePreviewRule]:
        return [
            BankRulePreviewRule(
                id=uuid, match=reach.rules[uuid].match, signature=reach.rules[uuid].signature,
                label=reach.labels.get(uuid), count=count,
            )
            for uuid, count in sorted(counts.items(), key=lambda item: -item[1])
        ]

    kept = dict(reach.kept)
    if reach.yielded:
        kept[TypeSource.RULE] = sum(reach.yielded.values())
    return BankTypeRulePreview(
        pattern=reach.candidate.signature,
        touched_count=len(reach.touched),
        changed_count=sum(kind is not rule.type for _, _, kind in reach.touched),
        touched=operations(reach.touched),
        taken=rules(reach.taken),
        overridden_count=len(reach.overridden),
        overridden=operations(reach.overridden),
        yielded=rules(reach.yielded),
        kept_count=sum(kept.values()) + len(reach.overridden),
        kept=[BankRulePreviewKept(reason=reason, count=count) for reason, count in kept.items()],
        side_count=reach.side,
        recurring=reach.recurring,
    )


def write_rule(
    session: Session, user_uuid: str, master_key: str, rule: BankTypeRuleWrite, replacing: str | None = None
) -> BankTypeRuleItem:
    """Save a rule written by hand, in place of `replacing` when it edits one.

    With `take_overrides`, the operations the user had typed by hand as
    something else are handed to the rule: their own choice is withdrawn, as
    « Annuler » in the history would.
    """
    reach = _rule_reach(session, user_uuid, master_key, rule, replacing)
    if replacing is not None and replacing not in reach.rules:
        raise RuleNotFoundError(replacing)
    if rule.take_overrides:
        for movement, _, _ in reach.overridden:
            movement.row.type_override_enc = None
            movement.row.type_override_at = None
            session.add(movement.row)
    row = save_written_rule(
        session, user_uuid, master_key, rule.match, rule.text, rule.account_id, rule.is_credit, rule.type, replacing,
    )
    return next(item for item in list_type_rules(session, user_uuid, master_key) if item.id == row.uuid)


def _rule_account_bidx(accounts: _Accounts, account_id: str | None, master_key: str) -> str | None:
    if account_id is None:
        return None
    bidx = hash_index(account_id, master_key)
    if bidx not in accounts.by_bidx:
        raise RuleAccountNotFoundError(account_id)
    return bidx


def _readable_row(session: Session, accounts: _Accounts, transaction_id: str) -> BankTransaction:
    row = session.get(BankTransaction, transaction_id)
    if row is None or row.account_id_bidx not in accounts.readable:
        raise TransactionNotFoundError(transaction_id)
    return row


def _typed_history(session: Session, user_uuid: str, master_key: str, accounts: _Accounts):
    """Every stored operation with its label and type, paired across the
    whole history."""
    pairing = _pairing(session, user_uuid, master_key, accounts)
    movements = _load_movements(session, master_key, accounts.readable, None)
    transfer_legs = _internal_transfer_legs(movements, pairing)
    filing = _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs)
    for index, movement in enumerate(movements):
        label = _label(movement, master_key)
        yield movement, label, _filed(movements, transfer_legs, index, label, filing)


def _transaction_item(
    session: Session, user_uuid: str, master_key: str, accounts: _Accounts, row: BankTransaction
) -> BankTransactionItem:
    """One operation exactly as its month's list shows it."""
    day = row_date(row, master_key)
    pairing = _pairing(session, user_uuid, master_key, accounts)
    if day is None:
        movements = _load_movements(session, master_key, [row.account_id_bidx], None)
        transfer_legs: dict[int, _TransferLeg] = {}
    else:
        movements, transfer_legs = _paired_movements(
            session, master_key, accounts.readable, [f"{day:%Y-%m}"], pairing,
        )
    [index] = [i for i, m in enumerate(movements) if m.row.uuid == row.uuid]
    filing = _filing(session, user_uuid, master_key, accounts, pairing.patterns, movements, transfer_legs)
    return _item_builder(movements, transfer_legs, accounts, filing)(index)


def _empty(periods: list[str]) -> BankFlowsResponse:
    return BankFlowsResponse(
        currency="EUR",
        months=[
            BankFlowMonth(period=p, inflow=Decimal("0"), outflow=Decimal("0"), net=Decimal("0"))
            for p in periods
        ],
        inflow=Decimal("0"),
        outflow=Decimal("0"),
        net=Decimal("0"),
        monthly_inflow=Decimal("0"),
        monthly_outflow=Decimal("0"),
        covered_months=0,
        account_count=0,
        account_names=[],
        internal_transfers_excluded=0,
        internal_transfers_amount=Decimal("0"),
        pending_count=0,
        pending_inflow=Decimal("0"),
        pending_outflow=Decimal("0"),
        other_currencies=[],
    )


def _empty_month(period: str) -> BankTransactionsResponse:
    return BankTransactionsResponse(
        period=period,
        currency="EUR",
        inflow=Decimal("0"),
        outflow=Decimal("0"),
        net=Decimal("0"),
        internal_transfers_excluded=0,
        internal_transfers_amount=Decimal("0"),
        pending_count=0,
        pending_inflow=Decimal("0"),
        pending_outflow=Decimal("0"),
        other_currencies=[],
        transactions=[],
    )
