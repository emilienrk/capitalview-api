"""Which stored transaction an imported stock row stands for, and what the
import does with it.

Rules: docs/stock-ledger.md — D1 to D5. Every amount is encrypted, so the
stored rows are compared in memory after decryption, scoped to one account.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from dtos.imports import StockImportMatch, StockImportRowPreview
from services.imports.dedup import make_fingerprint
from services.transaction_origin import ORIGIN_MANUAL

STATUS_NEW = "new"
STATUS_DUPLICATE = "duplicate"
STATUS_PROBABLE = "probable_duplicate"
STATUS_REPLACES_MANUAL = "replaces_manual"
STATUS_AMBIGUOUS = "ambiguous"

KEEP = "keep"
SKIP = "skip"
REPLACE = "replace"
DECISIONS = (KEEP, SKIP, REPLACE)

# The day a user sees: a file without hours (00:00) and an order typed at
# 17:30 are the same day; two days apart is already two real orders (D2).
_PARIS = ZoneInfo("Europe/Paris")
# A price typed fees included still matches (0.5 % on a PEA order).
PRICE_TOLERANCE = Decimal("0.01")
# A quantity rounded by one side (0.0554 for 0.055378) still matches.
QUANTITY_TOLERANCE = Decimal("0.001")


def as_utc(value) -> datetime | None:
    """Stored as a naive datetime read as UTC; a file row as the ISO string it
    will be stored from."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _day(value) -> date | None:
    at = as_utc(value)
    return at.replace(tzinfo=timezone.utc).astimezone(_PARIS).date() if at else None


def _decimal(value) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return Decimal("0")


def _places(value: Decimal) -> int:
    return max(0, -value.normalize().as_tuple().exponent)


def same_quantity(a: Decimal, b: Decimal) -> bool:
    """Equal at the coarser precision of the two, and within QUANTITY_TOLERANCE."""
    if a == b:
        return True
    step = Decimal(1).scaleb(-min(_places(a), _places(b)))
    if a.quantize(step) != b.quantize(step):
        return False
    return abs(a - b) <= QUANTITY_TOLERANCE * max(abs(a), abs(b))


def close_price(a: Decimal, b: Decimal) -> bool:
    if a == b:
        return True
    return abs(a - b) <= PRICE_TOLERANCE * max(abs(a), abs(b))


def _kind(asset_key: str, tx_type: str) -> str:
    # Same quirk as the fingerprint: a euro gift once stored as a dividend.
    return "DIVIDEND" if asset_key == "EUR" and tx_type == "GIFT" else tx_type


def looks_alike(row: StockImportRowPreview, tx) -> bool:
    """D1: same asset, same type, same day in Paris, same quantity, close price;
    a cash row compares its amount to the cent."""
    asset = (row.asset_key or "").strip().upper()
    if asset != tx.asset_key.strip().upper() or _kind(asset, row.type) != _kind(asset, tx.type):
        return False
    if _day(row.executed_at) != _day(tx.executed_at):
        return False
    amount = _decimal(row.amount)
    if asset == "EUR":
        cent = Decimal("0.01")
        return amount.quantize(cent) == Decimal(tx.amount).quantize(cent)
    return same_quantity(amount, Decimal(tx.amount)) and close_price(_decimal(row.price_per_unit), Decimal(tx.price_per_unit))


def _is_exact(row: StockImportRowPreview, tx) -> bool:
    return make_fingerprint(row.executed_at, row.asset_key or "", row.type, row.amount) == make_fingerprint(
        tx.executed_at, tx.asset_key, tx.type, tx.amount
    )


def _is_identical(row: StockImportRowPreview, tx) -> bool:
    """Every field a replacement would write already holds the file's value."""
    return (
        _is_exact(row, tx)
        and _decimal(row.price_per_unit) == Decimal(tx.price_per_unit)
        and _decimal(row.fees) == Decimal(tx.fees)
        and (row.notes or None) == (tx.notes or None)
    )


def _distance(row: StockImportRowPreview, tx) -> tuple:
    at = as_utc(row.executed_at)
    seconds = abs((at - tx.executed_at).total_seconds()) if at else 0
    price = abs(_decimal(row.price_per_unit) - Decimal(tx.price_per_unit))
    return (not _is_exact(row, tx), seconds, price)


def _pair(candidates: list[list]) -> dict[int, object]:
    """One stored row per file row at most, and as many pairs as possible
    (augmenting paths: the lists are a handful long)."""
    owner: dict[str, int] = {}

    def claim(i: int, seen: set[str]) -> bool:
        for tx in candidates[i]:
            if tx.id in seen:
                continue
            seen.add(tx.id)
            if tx.id not in owner or claim(owner[tx.id], seen):
                owner[tx.id] = i
                return True
        return False

    for i in range(len(candidates)):
        claim(i, set())
    by_id = {tx.id: tx for options in candidates for tx in options}
    return {i: by_id[tx_id] for tx_id, i in owner.items()}


def _clusters(candidates: list[list]) -> list[int]:
    """Rows linked through a stored row they could both be."""
    parent = list(range(len(candidates)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first: dict[str, int] = {}
    for i, options in enumerate(candidates):
        for tx in options:
            if tx.id in first:
                parent[find(i)] = find(first[tx.id])
            else:
                first[tx.id] = i
    return [find(i) for i in range(len(candidates))]


def classify_stock_rows(rows: list[StockImportRowPreview], stored: list) -> list[list]:
    """Set each row's status, the stored row it looks like and the default
    decision (D3, D4); return each row's candidates. `stored` are the account's
    real rows, decrypted, provisions left out (they are derived, P1)."""
    candidates = [
        [] if row.error else sorted((tx for tx in stored if looks_alike(row, tx)), key=lambda tx, r=row: _distance(r, tx))
        for row in rows
    ]
    paired = _pair(candidates)
    clusters = _clusters(candidates)
    cluster_rows: dict[int, list[int]] = {}
    cluster_stored: dict[int, set[str]] = {}
    for i, options in enumerate(candidates):
        if options:
            cluster_rows.setdefault(clusters[i], []).append(i)
            cluster_stored.setdefault(clusters[i], set()).update(tx.id for tx in options)

    for i, row in enumerate(rows):
        options = candidates[i]
        if not options:
            row.status, row.match, row.decision = STATUS_NEW, None, KEEP
            continue
        members = cluster_rows[clusters[i]]
        clear = len(members) == len(cluster_stored[clusters[i]]) and all(j in paired for j in members)
        tx = paired.get(i, options[0])
        row.match = StockImportMatch(
            id=tx.id,
            executed_at=tx.executed_at.isoformat(),
            amount=float(tx.amount),
            price_per_unit=float(tx.price_per_unit),
            fees=float(tx.fees),
            origin=tx.origin,
            identical=_is_identical(row, tx),
        )
        if not clear:
            # More look-alikes on one side than the other: a row left without a
            # stored twin is a further real order, the others probably not.
            row.status, row.decision = STATUS_AMBIGUOUS, (SKIP if i in paired else KEEP)
        elif tx.origin == ORIGIN_MANUAL:
            row.status, row.decision = STATUS_REPLACES_MANUAL, REPLACE
        elif _is_exact(row, tx):
            row.status, row.decision = STATUS_DUPLICATE, SKIP
        else:
            row.status, row.decision = STATUS_PROBABLE, SKIP
        row.is_duplicate = row.status != STATUS_NEW
    return candidates


def resolve_stock_rows(
    rows: list[StockImportRowPreview], stored: list, skip_duplicates: bool
) -> tuple[list[StockImportRowPreview], list[tuple[StockImportRowPreview, str]], int]:
    """What the confirmed import writes (D5): rows to create, rows replacing a
    stored one (its id), and how many are skipped.

    Classified again here, never trusted from the client: a replacement only
    targets one of the row's own candidates, each at most once. A client
    sending no decision gets the defaults, or every row when it asked not to
    skip duplicates.
    """
    server = [row.model_copy() for row in rows]
    candidates = classify_stock_rows(server, stored)
    create: list[StockImportRowPreview] = []
    replace: list[tuple[StockImportRowPreview, str]] = []
    skipped = 0
    targeted: set[str] = set()
    for row, checked, options in zip(rows, server, candidates):
        decision = row.decision if row.decision in DECISIONS else (checked.decision if skip_duplicates else KEEP)
        if decision == SKIP:
            skipped += 1
            continue
        if decision == REPLACE:
            ids = [tx.id for tx in options if tx.id not in targeted]
            wanted = row.match.id if row.match else None
            target = wanted if wanted in ids else (checked.match.id if checked.match and checked.match.id in ids else None)
            if target is not None:
                targeted.add(target)
                replace.append((row, target))
                continue
        create.append(row)
    return create, replace, skipped
