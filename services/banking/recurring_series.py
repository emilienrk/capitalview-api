"""
The recurring payments and recurring income of a user, derived on each rebuild
of the transfer patterns: the series `recurrence.py` finds in their debits and
in their credits, with what the user said of them (`recurring_decisions.py`)
laid over. A decision holds one direction, and only ever meets series of it.

Called by `flows.transfer_patterns` with the operations it already read and
typed, so that this module reads no row and imports no reader: movements in,
stored recurring payments out.

A decision finds its series again by its anchors — the operations it covered
when decided — and failing that by its identity, when those operations were
imported again under other ids. A confirmed decision nothing matches any
longer grows its own series from its operations (`recurrence.seed_series`):
that is also how an operation the user marked by hand becomes a recurring payment.
The latest decision on a series wins; one decision may hold several series,
merged by the user.

Rules: docs/bank-sorting.md — R42, R44, R47, R48.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import NamedTuple

from dtos.banking import BankTransferStatus, CashflowType, RecurringDirection
from services.banking import recurrence
from services.banking.cashflow_types import CANCELLATIONS, TRANSFERS
from services.banking.label_groups import group_name
from services.banking.merchants import (
    Idf,
    MerchantKey,
    group_merchants,
    merchant_words,
    same_merchant,
)
from services.banking.recurrence import CADENCE, RecurrenceOp, Series
from services.banking.recurring_decisions import CONFIRMED, REFUSED, Decision, group_roots, kind_of, merged_view
from services.banking.transfer_patterns import (
    CANCELLED,
    EXTRA,
    MANUAL,
    REFUND,
    REGULAR,
    StoredRecurring,
    RecurringMember,
)
from services.encryption import hash_index

CANDIDATE = "candidate"
# A decision found again by its identity: an amount within a quarter of the
# one recorded, since a price moves between an import and the next.
IDENTITY_AMOUNT_SHARE = Decimal("0.25")


class Movement(NamedTuple):
    """What the rebuild knows of one operation."""
    index: int
    uuid: str
    account: str
    period: str
    day: date | None
    # The card payment's own date when the bank gives it.
    paid_on: date | None
    amount: Decimal
    currency: str
    is_credit: bool
    is_final: bool
    label: str | None
    leg: BankTransferStatus | None
    type: CashflowType
    # On a regulated savings account.
    regulated: bool = False
    # Counted as the deposit or withdrawal the user said it is: an investment,
    # whatever rhythm it keeps.
    deposit: bool = False
    # The rule typing it, when one does.
    rule: str | None = None


@dataclass
class Derived:
    recurring: list[StoredRecurring] = field(default_factory=list)
    # "YYYY-MM" -> recurring payment questions carried by an operation of that month.
    questions: dict[str, int] = field(default_factory=dict)


@dataclass
class _Held:
    """A series and the decision laid over it, if any."""
    series: Series
    decision: Decision | None = None
    # Found sure enough to offer: a series nobody offers is kept only when a
    # decision holds it.
    offered: bool = False
    manual: list[RecurrenceOp] = field(default_factory=list)
    # What its decision detached: never a member, not even a refund.
    excluded: set[str] = field(default_factory=set)
    # Merged from several decisions: the one each operation came with, and
    # each of those with its name, the earliest first.
    parts: dict[str, str] = field(default_factory=dict)
    part_names: list[tuple[str, str]] = field(default_factory=list)


def derive(
    movements: list[Movement],
    decisions: list[Decision],
    account_uuids: dict[str, str],
    master_key: str,
) -> Derived:
    debits, credits = _eligible(movements)
    keys = {m.index: merchant_words(m.label) for m in debits + credits}
    merchants = group_merchants(keys.values())
    idf = Idf(keys.values())
    ops = {m.index: _op(m, merchants[keys[m.index]]) for m in debits + credits}
    heads: dict[int, set[str]] = defaultdict(set)
    for key in keys.values():
        if not key[0].startswith("#"):
            heads[merchants[key]].add(key[0])
    by_uuid = {m.uuid: m for m in debits + credits}
    debit_ops = [ops[m.index] for m in debits]
    credit_ops = [ops[m.index] for m in credits]

    held = _held(debit_ops, CashflowType.EXPENSE) + _held(credit_ops, CashflowType.INCOME)
    refs = {hash_index(m.uuid, master_key): m.uuid for m in debits + credits}
    roots = group_roots(decisions)
    view = merged_view(decisions, roots)

    def covering(decision: Decision) -> set[str]:
        return {refs[ref] for ref in decision.anchors | decision.includes if ref in refs}

    # Each part of a merge finds its own series, by its own operations; the
    # group then reads as one decision, its root's.
    _attach_by_anchors(held, decisions, {d.uuid: covering(d) for d in decisions}, view, roots)
    _attach_by_identity(held, decisions, keys, by_uuid, idf, account_uuids, roots)
    held += _seeds(
        held, list(view.values()), {d.uuid: covering(d) for d in view.values()}, ops, by_uuid, roots,
        {CashflowType.EXPENSE: debit_ops, CashflowType.INCOME: credit_ops},
    )
    grouped = _merged(held, roots, view, by_uuid)
    _corrections(grouped, list(view.values()), ops, by_uuid, refs)

    derived = Derived()
    # A credit an income holds is no refund of a payment, unless the user said
    # that income is none.
    taken_refunds: set[str] = {
        op.id for entry in grouped
        if entry.series.kind is CashflowType.INCOME and (entry.decision is None or entry.decision.status != REFUSED)
        for op in entry.series.regular + entry.series.extras
    }
    for entry in grouped:
        stored = _stored(entry, keys, heads, by_uuid, account_uuids, credit_ops, taken_refunds)
        if stored is None:
            continue
        derived.recurring.append(stored)
        if stored.question:
            period = by_uuid[stored.carrier].period
            derived.questions[period] = derived.questions.get(period, 0) + 1
    derived.recurring.sort(key=lambda s: (s.first, s.key))
    derived.questions = dict(sorted(derived.questions.items()))
    return derived


def _held(ops: list[RecurrenceOp], kind: CashflowType) -> list[_Held]:
    detection = recurrence.detect(ops, kind)
    held = []
    for series in detection.series:
        held.append(_Held(series, offered=recurrence.offered(series, recurrence.features(series, detection))))
    return held


def annual_estimate(stored: StoredRecurring) -> Decimal:
    """What it costs, or brings, a year at its current amount: a recurring
    payment billed every four weeks is paid thirteen times."""
    return stored.amount * CADENCE[stored.cadence].per_year


def occurrence_count(stored: StoredRecurring) -> int:
    return sum(1 for member in stored.members if member.role in (REGULAR, CANCELLED))


def _eligible(movements: list[Movement]) -> tuple[list[Movement], list[Movement]]:
    """Final debits outside internal transfers, a debit its refund or rejection
    cancelled included for its rhythm; unpaired final credits, for income and
    for refunds. None the user said is a deposit or withdrawal."""
    debits, credits = [], []
    for m in movements:
        if not m.is_final or m.day is None or m.amount <= 0 or m.deposit:
            continue
        if m.is_credit:
            if m.leg is None:
                credits.append(m)
        elif m.leg not in TRANSFERS:
            debits.append(m)
    return debits, credits


def _op(m: Movement, merchant: int) -> RecurrenceOp:
    return RecurrenceOp(
        m.uuid, m.account, m.paid_on or m.day, m.amount, m.currency, m.type,
        m.leg in CANCELLATIONS, merchant, m.regulated,
    )


def _attach_by_anchors(
    held: list[_Held], decisions: list[Decision], covered: dict[str, set[str]],
    view: dict[str, Decision], roots: dict[str, str],
) -> None:
    """Each series takes the decision sharing the most of its operations, the
    latest on a tie — unless the user set that decision's cadence and the
    series runs at another: an operation marked as a yearly charge is not the
    monthly series of purchases it happened to fall into."""
    for entry in held:
        ids = {op.id for op in entry.series.regular + entry.series.extras}
        best: tuple[int, int] | None = None
        for order, decision in enumerate(decisions):
            if kind_of(decision) is not entry.series.kind:
                continue
            cadence = view[roots[decision.uuid]].cadence
            forced = CADENCE.get(cadence) if cadence else None
            if forced is not None and not recurrence.compatible(forced, entry.series.cadence):
                continue
            shared = len(ids & covered[decision.uuid])
            if shared and (best is None or (shared, order) > best):
                best, entry.decision = (shared, order), decision


def _attach_by_identity(
    held: list[_Held],
    decisions: list[Decision],
    keys: dict[int, MerchantKey],
    by_uuid: dict[str, Movement],
    idf: Idf,
    account_uuids: dict[str, str],
    roots: dict[str, str],
) -> None:
    """A decision none of whose operations is found any more — its account
    imported again — takes the series of the same merchant, on one of its
    accounts, at a compatible cadence and a nearby amount. Not a part of a
    merge whose group holds a series already."""
    attached = {roots[entry.decision.uuid] for entry in held if entry.decision}
    for decision in decisions:
        if roots[decision.uuid] in attached:
            continue
        identity = decision.identity
        cadence = CADENCE.get(identity.cadence)
        for entry in held:
            series = entry.series
            if entry.decision is not None or cadence is None or not recurrence.compatible(cadence, series.cadence):
                continue
            if kind_of(decision) is not series.kind:
                continue
            accounts = {account_uuids.get(op.account) for op in series.regular}
            if not accounts & set(identity.accounts):
                continue
            amount = recurrence.current_amount(series)
            if abs(amount - identity.amount) > IDENTITY_AMOUNT_SHARE * identity.amount:
                continue
            if not same_merchant(tuple(identity.words), keys[by_uuid[series.last.id].index], idf):
                continue
            entry.decision = decision


def _seeds(
    held: list[_Held],
    decisions: list[Decision],
    covered: dict[str, set[str]],
    ops: dict[int, RecurrenceOp],
    by_uuid: dict[str, Movement],
    roots: dict[str, str],
    sides: dict[CashflowType, list[RecurrenceOp]],
) -> list[_Held]:
    """A confirmed decision no series carries grows one from its latest
    operation of its direction: an operation marked by hand, or a series the
    detection no longer finds. A merge grows one for its whole group."""
    attached = {roots[entry.decision.uuid] for entry in held if entry.decision}
    in_series = {op.id for entry in held if entry.decision or entry.offered for op in entry.series.regular + entry.series.extras}
    pools = {kind: [op for op in side if op.id not in in_series] for kind, side in sides.items()}
    seeds = []
    for decision in decisions:
        if decision.status != CONFIRMED or decision.uuid in attached:
            continue
        kind = kind_of(decision)
        own = sorted(
            (
                ops[by_uuid[uuid].index] for uuid in covered[decision.uuid]
                if by_uuid[uuid].is_credit is (kind is CashflowType.INCOME)
            ),
            key=lambda op: (op.day, op.id),
        )
        if not own:
            continue
        cadence = CADENCE.get(decision.cadence or decision.identity.cadence)
        series = recurrence.seed_series(own[-1], pools[kind], cadence, kind)
        taken = {op.id for op in series.regular}
        pools[kind] = [op for op in pools[kind] if op.id not in taken]
        seeds.append(_Held(series, decision))
    return seeds


def _merged(
    held: list[_Held], roots: dict[str, str], view: dict[str, Decision], by_uuid: dict[str, Movement],
) -> list[_Held]:
    """One entry per group of decisions, its series merged and read as its
    root; undecided series as found."""
    by_group: dict[str, list[_Held]] = defaultdict(list)
    kept: list[_Held] = []
    for entry in held:
        if entry.decision is None:
            if entry.offered:
                kept.append(entry)
        else:
            by_group[roots[entry.decision.uuid]].append(entry)
    for root, entries in by_group.items():
        merged = _parts(entries, root, by_uuid)
        if len(entries) == 1:
            entries[0].decision = view[root]
            kept.append(entries[0])
            continue
        latest = max(entries, key=lambda e: (e.series.last.day, e.series.last.id))
        regular = {op.id: op for e in entries for op in e.series.regular}
        extras = {op.id: op for e in entries for op in e.series.extras if op.id not in regular}
        series = Series(
            latest.series.cadence, list(regular.values()), list(extras.values()),
            variable=any(e.series.variable for e in entries),
            merchants=set().union(*(e.series.merchants for e in entries)),
            links=[link for e in entries for link in e.series.links],
            kind=latest.series.kind,
        )
        series.sort()
        kept.append(_Held(series, view[root], any(e.offered for e in entries), parts=merged[0], part_names=merged[1]))
    return kept


def _parts(
    entries: list[_Held], root: str, by_uuid: dict[str, Movement],
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Which decision of a merge each operation came with, and the name each
    goes by: the one its user gave a merged decision, else its bank's — the
    root's own name being the whole merge's. Empty for a single decision."""
    by_decision: dict[str, list[_Held]] = defaultdict(list)
    for entry in entries:
        by_decision[entry.decision.uuid].append(entry)
    if len(by_decision) < 2:
        return {}, []
    parts: dict[str, str] = {}
    named: list[tuple[date, str, str]] = []
    for uuid, own in by_decision.items():
        for entry in own:
            for op in entry.series.regular + entry.series.extras:
                parts.setdefault(op.id, uuid)
        latest = max(own, key=lambda e: (e.series.last.day, e.series.last.id))
        bank_name = _names(latest.series, by_uuid)[0] if latest.series.regular else ""
        decision = own[0].decision
        name = (decision.name if uuid != root else None) or bank_name
        named.append((min(e.series.first.day for e in own), uuid, name))
    return parts, [(uuid, name) for _, uuid, name in sorted(named)]


def _corrections(
    entries: list[_Held], decisions: list[Decision], ops: dict[int, RecurrenceOp], by_uuid: dict[str, Movement],
    refs: dict[str, str],
) -> None:
    """What the user attached or detached by hand, over what was detected: an
    operation they attached belongs to their recurring payment alone."""
    claimed: dict[str, str] = {}
    for decision in decisions:
        for ref in decision.includes:
            if ref in refs:
                claimed[refs[ref]] = decision.uuid
    for entry in entries:
        decision = entry.decision
        own = decision.uuid if decision else None
        excluded = {refs[ref] for ref in decision.excludes if ref in refs} if decision else set()
        entry.excluded = excluded
        series = entry.series
        series.regular = [op for op in series.regular if op.id not in excluded and claimed.get(op.id, own) == own]
        series.extras = [op for op in series.extras if op.id not in excluded and claimed.get(op.id, own) == own]
        if decision is None:
            continue
        present = {op.id for op in series.regular + series.extras}
        entry.manual = sorted(
            (ops[by_uuid[uuid].index] for uuid, owner in claimed.items()
             if owner == decision.uuid and uuid not in present and uuid not in excluded),
            key=lambda op: (op.day, op.id),
        )
        if decision.cadence in CADENCE:
            series.cadence = CADENCE[decision.cadence]


def _stored(
    entry: _Held,
    keys: dict[int, MerchantKey],
    heads: dict[int, set[str]],
    by_uuid: dict[str, Movement],
    account_uuids: dict[str, str],
    credit_ops: list[RecurrenceOp],
    taken_refunds: set[str],
) -> StoredRecurring | None:
    series, decision = entry.series, entry.decision
    income = series.kind is CashflowType.INCOME
    # Attached by hand on the series' own side, or on the other: a refund of a
    # payment, a sum taken back from an income.
    own_side = [op for op in entry.manual if by_uuid[op.id].is_credit is income]
    other_side = [op for op in entry.manual if by_uuid[op.id].is_credit is not income]
    if not series.regular:
        if not own_side:
            return None
        series.regular = own_side
        own_side = []
    if decision is None:
        state = CANDIDATE
    else:
        state = CONFIRMED if decision.status == CONFIRMED else REFUSED
    counted = state == CONFIRMED

    # An income is never refunded on its own: a payer the user also pays
    # (a parent, a friend) would read as taking it back.
    linked = [] if income else [
        op for op in recurrence.linked_refunds(series, credit_ops, _refunding(series, heads))
        if op.id not in taken_refunds and op.id not in entry.excluded
    ]
    refunds = linked + other_side
    taken_refunds.update(op.id for op in refunds)

    members = [
        _member(by_uuid[op.id], CANCELLED if op.cancelled else REGULAR, series.kind, entry.parts) for op in series.regular
    ] + [_member(by_uuid[op.id], EXTRA, series.kind, entry.parts) for op in series.extras] + [
        _member(by_uuid[op.id], MANUAL, series.kind, entry.parts) for op in own_side
    ] + [_member(by_uuid[op.id], REFUND, series.kind, entry.parts) for op in refunds]

    carrier = recurrence.carrier(series)
    question = state == CANDIDATE and carrier is not None
    name, renamed = _names(series, by_uuid)
    stored = StoredRecurring(
        key=decision.uuid if decision else series.first.id,
        decision=decision.uuid if decision else None,
        direction=(RecurringDirection.INCOME if income else RecurringDirection.EXPENSE).value,
        state=state,
        cadence=series.cadence.name,
        variable=series.variable,
        currency=series.currency,
        members=members,
        levels=[tuple(level) for level in recurrence.levels(series)],
        episodes=recurrence.episodes(series)[0],
        first=series.first.day,
        last=series.last.day,
        amount=recurrence.current_amount(series),
        name=(decision.name if decision else None) or name,
        renamed=renamed,
        accounts=sorted({account_uuids.get(op.account, op.account) for op in series.regular + series.extras}),
        last_account=series.last.account,
        carrier=carrier.id if carrier else None,
        question=question,
        counted=counted,
        words=list(keys[by_uuid[series.last.id].index]),
        nature=decision.nature if decision else None,
        ended_on=decision.ended_on if decision else None,
        parts=entry.part_names,
    )
    latest = stored.latest_paid
    typing = by_uuid[latest.uuid] if latest else None
    if typing is not None and typing.rule is not None and typing.type is not series.kind:
        stored.retyped = (typing.type.value, typing.rule)
    return stored


def _refunding(series: Series, heads: dict[int, set[str]]) -> set[int]:
    """The merchants a refund of the series may come from: its own, and any
    whose label starts with the same word as one of theirs. A supplier writes
    its refunds its own way ("EDF CLT PART RBT" for "EDF clients
    particuliers"), too short to read as the same merchant, but it keeps its
    name first."""
    own = set().union(*(heads.get(m, set()) for m in series.merchants))
    return set(series.merchants) | {m for m, first in heads.items() if first & own}


def _member(m: Movement, role: str, kind: CashflowType, parts: dict[str, str]) -> RecurringMember:
    return RecurringMember(
        m.uuid, role, m.day, m.amount, m.is_credit, m.type is kind,
        m.label if role == REFUND else None, parts.get(m.uuid),
    )


def _names(series: Series, by_uuid: dict[str, Movement]) -> tuple[str, list[tuple[date, str, str]]]:
    """The name its last operation's merchant goes by, and each time the series
    moved on to a merchant it had not been paid under before."""
    occurrences: dict[int, list[tuple[date | None, str | None]]] = defaultdict(list)
    order: list[int] = []
    for op in series.regular:
        if op.merchant not in occurrences:
            order.append(op.merchant)
        occurrences[op.merchant].append((by_uuid[op.id].day, by_uuid[op.id].label))
    name = {merchant: group_name(occurrences[merchant]) for merchant in order}
    renamed = []
    seen = {series.regular[0].merchant}
    for before, after in zip(series.regular, series.regular[1:]):
        if after.merchant not in seen:
            seen.add(after.merchant)
            renamed.append((by_uuid[after.id].day, name[before.merchant], name[after.merchant]))
    return name[series.last.merchant], renamed
