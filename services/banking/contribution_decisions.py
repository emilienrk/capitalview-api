"""
What the user said of an operation facing a deposit or a withdrawal they
declared on an investment account: it is that movement, or it is not.

A same-day amount is only a coincidence until the user says so — a 200 € card
payment the day of a 200 € deposit looks the same (services/banking/contributions.py).
So the question is asked, and the answer kept on both sides, as a pair decision
keeps its two legs:

- **yes** binds the operation to that declared movement, whatever else matches
  that day, and counts it as an investment — out of any pair but one the user
  binds, which withdraws the yes, as a type given by hand does. It also vouches
  for its label: the next operation of that label, from that account, facing
  on the very day a movement of that same investment account, is that movement
  again. That lesson
  is drawn from the whole history once, with the transfer patterns
  (`flows.transfer_patterns`), so every page reads an operation the same way;
- **no** takes the operation out of the matching: it reads as any other, and
  the declared movement is free to face another one.

A declared movement nothing faces can also be hidden from the list of those
(`flows._unfaced`): the user knows where the money went. It stays in the
matching, so an account added since still faces it.

A decision holds while its two sides still face each other (`contributions.fits`):
a deposit deleted or moved since leaves the operation read as if nothing had
been said. A rule teaches nothing here: it speaks for a label, and one label may
go to the investment account one day and anywhere the next.

Rules: docs/bank-sorting.md — R16, R19, R26.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlmodel import Session, select

from dtos.banking import BankContributionDecisionKind
from models.banking import BankContributionDecision, BankHiddenContribution
from models.currency import BASE_CURRENCY
from services.banking.contributions import Candidate, Contribution, fits, load_contributions
from services.banking.linking import readable_account_bidxs
from services.banking.transactions import row_date
from services.banking.transfer_decisions import DecisionError, _Leg, _readable_leg
from services.encryption import decrypt_data, encrypt_data, hash_index


class ContributionNotFoundError(LookupError):
    """No deposit or withdrawal of this user's has this id."""


@dataclass
class ContributionDecisions:
    # Operation ref bidx -> the declared movement's ref bidx, by answer.
    confirmed: dict[str, str] = field(default_factory=dict)
    refused: dict[str, str] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.confirmed or self.refused)


def load_contribution_decisions(session: Session, user_uuid: str, master_key: str) -> ContributionDecisions:
    decisions = ContributionDecisions()
    for row in session.exec(
        select(BankContributionDecision).where(
            BankContributionDecision.user_uuid_bidx == hash_index(user_uuid, master_key)
        )
    ).all():
        kind = BankContributionDecisionKind(decrypt_data(row.kind_enc, master_key))
        answers = decisions.confirmed if kind is BankContributionDecisionKind.CONTRIBUTION else decisions.refused
        answers[row.transaction_ref_bidx] = row.contribution_ref_bidx
    return decisions


def record_contribution_decision(
    session: Session,
    user_uuid: str,
    master_key: str,
    transaction_id: str,
    contribution_id: str,
    kind: BankContributionDecisionKind,
    also: Collection[tuple[str, str]] = (),
) -> None:
    """Say this operation is, or is not, that declared movement, replacing what
    was said of it before — and the same of the (operation, movement) pairs the
    user ticked beside it, all or none.

    A yes also drops the yes another operation held on the same movement: a
    deposit stands for one operation at most. And the type forced on the
    operation, if any: what it is decides how it counts.
    """
    user_bidx = hash_index(user_uuid, master_key)
    readable = set(readable_account_bidxs(session, user_bidx, master_key))
    declared = {contribution.ref: contribution for contribution in load_contributions(session, user_uuid, master_key).all()}
    for answered, answered_contribution in dict([(transaction_id, contribution_id), *also]).items():
        leg = _readable_leg(session, answered, readable, master_key)
        if answered_contribution not in declared:
            raise ContributionNotFoundError(answered_contribution)
        _record(session, user_bidx, master_key, leg, declared[answered_contribution], kind)
    session.commit()


def _record(
    session: Session, user_bidx: str, master_key: str, leg: _Leg, contribution: Contribution,
    kind: BankContributionDecisionKind,
) -> None:
    day = row_date(leg.row, master_key)
    if (
        day is None
        or leg.currency != BASE_CURRENCY
        or not fits(Candidate(0, day, leg.amount, leg.is_credit), contribution)
    ):
        raise DecisionError("Ce mouvement ne fait pas face à cette opération.")

    transaction_ref = hash_index(leg.row.uuid, master_key)
    contribution_ref = hash_index(contribution.ref, master_key)
    same_user = BankContributionDecision.user_uuid_bidx == user_bidx
    session.exec(sa.delete(BankContributionDecision).where(
        same_user, BankContributionDecision.transaction_ref_bidx == transaction_ref,
    ))
    if kind is BankContributionDecisionKind.CONTRIBUTION:
        for other in session.exec(
            select(BankContributionDecision).where(
                same_user, BankContributionDecision.contribution_ref_bidx == contribution_ref,
            )
        ).all():
            if BankContributionDecisionKind(decrypt_data(other.kind_enc, master_key)) is kind:
                session.delete(other)
        if leg.row.type_override_enc is not None:
            leg.row.type_override_enc = None
            leg.row.type_override_at = None
            session.add(leg.row)

    session.add(
        BankContributionDecision(
            user_uuid_bidx=user_bidx,
            kind_enc=encrypt_data(kind.value, master_key),
            transaction_ref_bidx=transaction_ref,
            account_bidx=leg.account_bidx,
            contribution_ref_bidx=contribution_ref,
            created_at=datetime.now(timezone.utc),
        )
    )
    # The next answer of the batch looks for the yes this one replaced.
    session.flush()


def drop_yes(session: Session, user_bidx: str, transaction_refs: list[str], master_key: str) -> None:
    """Withdraw the yes these operations held, uncommitted: binding one into a
    pair or typing it by hand says what it is instead. A no stays, being no
    claim about what the operation is."""
    for row in session.exec(
        select(BankContributionDecision).where(
            BankContributionDecision.user_uuid_bidx == user_bidx,
            BankContributionDecision.transaction_ref_bidx.in_(transaction_refs),  # type: ignore[attr-defined]
        )
    ).all():
        if BankContributionDecisionKind(decrypt_data(row.kind_enc, master_key)) is BankContributionDecisionKind.CONTRIBUTION:
            session.delete(row)


def forget_declared(session: Session, user_bidx: str, refs: Collection[str], master_key: str) -> None:
    """Delete, uncommitted, the answers about these declared movements, when
    their account goes: R19 leaves them without effect already, and no page
    could still show the account to withdraw them from. A re-import writes new
    uuids, so they would not hold again either."""
    if not refs:
        return
    ref_bidxs = [hash_index(ref, master_key) for ref in refs]
    for model in (BankContributionDecision, BankHiddenContribution):
        session.exec(
            sa.delete(model).where(
                model.user_uuid_bidx == user_bidx,
                model.contribution_ref_bidx.in_(ref_bidxs),  # type: ignore[attr-defined]
            )
        )


def hide_contribution(session: Session, user_uuid: str, master_key: str, contribution_id: str) -> str:
    """Keep this declared movement out of the list of those nothing faces; the
    id the history withdraws it under."""
    if contribution_id not in {c.ref for c in load_contributions(session, user_uuid, master_key).all()}:
        raise ContributionNotFoundError(contribution_id)
    user_bidx = hash_index(user_uuid, master_key)
    ref = hash_index(contribution_id, master_key)
    hidden = session.exec(select(BankHiddenContribution).where(
        BankHiddenContribution.user_uuid_bidx == user_bidx, BankHiddenContribution.contribution_ref_bidx == ref,
    )).first()
    if hidden is None:
        hidden = BankHiddenContribution(
            user_uuid_bidx=user_bidx, contribution_ref_bidx=ref, created_at=datetime.now(timezone.utc),
        )
        session.add(hidden)
        session.commit()
    return hidden.uuid


def hidden_contributions(session: Session, user_bidx: str) -> list[BankHiddenContribution]:
    return list(session.exec(
        select(BankHiddenContribution).where(BankHiddenContribution.user_uuid_bidx == user_bidx)
    ).all())


def forget_hidden(session: Session, user_uuid: str, master_key: str, hidden_id: str) -> bool:
    """Put one hidden movement back in the list; False when the user hid none under this id."""
    deleted = session.exec(
        sa.delete(BankHiddenContribution).where(
            BankHiddenContribution.uuid == hidden_id,
            BankHiddenContribution.user_uuid_bidx == hash_index(user_uuid, master_key),
        )
    )
    session.commit()
    return bool(deleted.rowcount)


def forget_operations(session: Session, user_bidx: str, refs: Collection[str]) -> int:
    """Delete, uncommitted, the answers about these operations, their blind
    indexes given, when the operations themselves go (docs/bank-ledger.md, L1).
    Returns how many went."""
    if not refs:
        return 0
    return session.exec(
        sa.delete(BankContributionDecision).where(
            BankContributionDecision.user_uuid_bidx == user_bidx,
            BankContributionDecision.transaction_ref_bidx.in_(list(refs)),  # type: ignore[attr-defined]
        )
    ).rowcount


def forget_contribution_decision(session: Session, user_uuid: str, master_key: str, decision_id: str) -> bool:
    """Withdraw one decision; False when the user holds none under this id."""
    deleted = session.exec(
        sa.delete(BankContributionDecision).where(
            BankContributionDecision.uuid == decision_id,
            BankContributionDecision.user_uuid_bidx == hash_index(user_uuid, master_key),
        )
    )
    session.commit()
    return bool(deleted.rowcount)
