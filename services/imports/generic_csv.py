"""
Generic CSV import with user-provided column mapping.

The user (frontend) supplies ``options`` describing how to read the file:

  {
    "mapping": {            # CSV column names → target fields
      "date": "Date",
      "type": "Type",              # optional (default per parser)
      "asset": "Symbole",          # asset symbol / ticker
      "quantity": "Quantité",
      "price": "Prix unitaire",    # optional
      "fees": "Frais",             # optional
    },
    "delimiter": ";",              # optional (auto-sniffed)
    "decimal_separator": ",",      # optional (auto: both handled)
    "date_format": "%d/%m/%Y",     # optional (auto: ISO, FR, US)
    "type_mapping": {"Achat": "BUY", "Vente": "SELL"},  # optional
  }

Rows that fail to parse are reported with an ``error`` field in the preview
instead of failing the whole import; confirm refuses rows still in error.
"""

import csv
import io
from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlmodel import Session

from dtos.imports import (
    ImportConfirmRequest,
    ImportConfirmResponse,
    ImportPreviewResponse,
    StockImportRowPreview,
    StockProvisionChange,
)
from models.enums import CryptoTransactionType, StockTransactionType
from services.imports._crypto_common import (
    CryptoImportParser,
    MappedRow,
    build_crypto_preview,
)
from services.imports.base import ImportCategory, ImportParser, header_has
from services.imports.registry import register
from services.imports.stock_matching import KEEP, REPLACE, classify_stock_rows, resolve_stock_rows
from services.transaction_origin import csv_origin

_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
    "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y",
    "%d-%m-%Y %H:%M:%S", "%d-%m-%Y",
    "%m/%d/%Y %H:%M:%S", "%m/%d/%Y",
    "%d.%m.%Y",
)


def parse_generic_date(value: str, date_format: str | None = None) -> datetime | None:
    value = value.strip()
    if not value:
        return None
    if date_format:
        try:
            return datetime.strptime(value, date_format)
        except ValueError:
            return None
    try:
        return datetime.fromisoformat(value.replace("Z", ""))
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def parse_generic_decimal(value: str, decimal_separator: str | None = None) -> Decimal | None:
    cleaned = value.strip().replace(" ", "").replace(" ", "")
    cleaned = "".join(c for c in cleaned if c in "0123456789.,-+")
    if not cleaned:
        return None
    if decimal_separator == ",":
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif decimal_separator == ".":
        cleaned = cleaned.replace(",", "")
    else:
        # Auto: if both present, the rightmost is the decimal separator
        if "," in cleaned and "." in cleaned:
            if cleaned.rfind(",") > cleaned.rfind("."):
                cleaned = cleaned.replace(".", "").replace(",", ".")
            else:
                cleaned = cleaned.replace(",", "")
        elif "," in cleaned:
            cleaned = cleaned.replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def read_rows(csv_content: str, options: dict) -> tuple[list[dict], list[str]]:
    """Read the CSV into dict rows. Returns (rows, warnings)."""
    if csv_content.startswith("\ufeff"):
        csv_content = csv_content[1:]

    warnings: list[str] = []
    delimiter = options.get("delimiter")
    if not delimiter:
        sample = "\n".join(csv_content.splitlines()[:5])
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t").delimiter
        except csv.Error:
            delimiter = ","
            warnings.append("Délimiteur non détecté, virgule utilisée par défaut")

    reader = csv.DictReader(io.StringIO(csv_content), delimiter=delimiter)
    return list(reader), warnings


def get_mapped(line: dict, mapping: dict, field: str) -> str:
    column = mapping.get(field)
    if not column:
        return ""
    for key, value in line.items():
        if key and key.strip().lower() == column.strip().lower():
            return (value or "").strip()
    return ""


def map_type(raw: str, type_mapping: dict, allowed: set[str], default: str | None = None) -> str | None:
    """Resolve a raw CSV type label to an allowed transaction type."""
    if not raw:
        return default
    # Explicit user mapping first (case-insensitive)
    for k, v in (type_mapping or {}).items():
        if k.strip().lower() == raw.strip().lower():
            return v.upper() if v.upper() in allowed else None
    upper = raw.strip().upper()
    if upper in allowed:
        return upper
    # Common FR/EN aliases
    aliases = {
        "ACHAT": "BUY", "VENTE": "SELL", "DÉPÔT": "DEPOSIT", "DEPOT": "DEPOSIT",
        "RETRAIT": "WITHDRAW", "DIVIDENDE": "DIVIDEND", "FRAIS": "FEE",
        "RÉCOMPENSE": "REWARD", "RECOMPENSE": "REWARD", "STAKING": "REWARD",
        "TRANSFERT": "TRANSFER", "WITHDRAWAL": "WITHDRAW", "CADEAU": "GIFT",
    }
    mapped = aliases.get(upper)
    if mapped and mapped in allowed:
        return mapped
    return None


# ── Generic STOCK parser ─────────────────────────────────────

_STOCK_TYPES = {t.value for t in StockTransactionType}


def parse_stock_rows(csv_content: str, options: dict) -> tuple[list[StockImportRowPreview], list[str]]:
    mapping = options.get("mapping") or {}
    type_mapping = options.get("type_mapping") or {}
    date_format = options.get("date_format")
    decimal_separator = options.get("decimal_separator")

    lines, warnings = read_rows(csv_content, options)
    rows: list[StockImportRowPreview] = []

    for i, line in enumerate(lines):
        raw_date = get_mapped(line, mapping, "date")
        raw_type = get_mapped(line, mapping, "type")
        raw_asset = get_mapped(line, mapping, "asset")
        raw_qty = get_mapped(line, mapping, "quantity")
        raw_price = get_mapped(line, mapping, "price")
        raw_fees = get_mapped(line, mapping, "fees")
        notes = get_mapped(line, mapping, "notes") or None

        error = None
        executed_at = parse_generic_date(raw_date, date_format)
        if executed_at is None:
            error = f"Date invalide: « {raw_date} »"

        tx_type = map_type(raw_type, type_mapping, _STOCK_TYPES, default="BUY")
        if tx_type is None and error is None:
            error = f"Type d'opération inconnu: « {raw_type} »"

        quantity = parse_generic_decimal(raw_qty, decimal_separator)
        if (quantity is None or quantity == 0) and error is None:
            error = f"Quantité invalide: « {raw_qty} »"

        price = parse_generic_decimal(raw_price, decimal_separator) if raw_price else Decimal("0")
        fees = parse_generic_decimal(raw_fees, decimal_separator) if raw_fees else Decimal("0")

        asset_key = raw_asset.upper() or None
        if tx_type in ("DEPOSIT", "GIFT"):
            asset_key = "EUR"
            price = Decimal("1")
            # Stored net, as the deposit form stores it: the fees never reach the account.
            if quantity is not None and fees:
                quantity = abs(quantity) - fees
                fees = Decimal("0")
                if quantity <= 0 and error is None:
                    error = f"Montant inférieur aux frais: « {raw_qty} »"

        rows.append(StockImportRowPreview(
            row_index=i,
            executed_at=executed_at.isoformat() if executed_at else raw_date,
            type=tx_type or (raw_type or "?"),
            asset_key=asset_key,
            amount=float(abs(quantity)) if quantity is not None else 0.0,
            price_per_unit=float(price or 0),
            fees=float(fees or 0),
            needs_asset_key=(asset_key is None and tx_type not in ("DEPOSIT", "WITHDRAW")),
            error=error,
            notes=notes,
        ))

    return rows, warnings


class _StockItem:
    """Adapter: preview row → object accepted by bulk_create_stock_transactions."""

    def __init__(self, row: StockImportRowPreview):
        self.asset_key = row.asset_key
        self.type = StockTransactionType(row.type)
        self.amount = Decimal(str(row.amount))
        self.price_per_unit = Decimal(str(row.price_per_unit))
        self.fees = Decimal(str(row.fees))
        self.executed_at = datetime.fromisoformat(row.executed_at)
        self.notes = row.notes


class _Planned:
    """A previewed row as the provision replay reads it (stored rows' shape)."""

    def __init__(self, row: StockImportRowPreview):
        from services.imports.stock_matching import as_utc

        self.type = row.type
        self.asset_key = row.asset_key or ""
        self.amount = Decimal(str(row.amount))
        self.price_per_unit = Decimal(str(row.price_per_unit))
        self.fees = Decimal(str(row.fees))
        self.executed_at = as_utc(row.executed_at)


def _stored_rows(session: Session, account_id: str, master_key: str) -> list:
    from services.encryption import hash_index
    from services.stock_provisions import read_account

    real, _ = read_account(session, hash_index(account_id, master_key), master_key)
    return [tx for _, tx in real]


def _provision_preview(
    session: Session, account_id: str, master_key: str, rows: list[StockImportRowPreview]
) -> list[StockProvisionChange]:
    """The provisions the import changes, with each row's default decision."""
    from services.encryption import hash_index
    from services.stock_provisions import simulate_provisions

    written = [r for r in rows if not r.error and r.decision in (KEEP, REPLACE)]
    removed = {r.match.id for r in written if r.decision == REPLACE and r.match}
    changes = simulate_provisions(
        session, hash_index(account_id, master_key), master_key, [_Planned(r) for r in written], removed
    )
    return [
        StockProvisionChange(
            executed_at=c.executed_at.isoformat(),
            before=c.before,
            after=c.after,
            absorbed_by=[at.isoformat() for at in c.absorbed_by],
        )
        for c in changes
    ]


def execute_stock_rows(
    session: Session,
    account_id: str,
    rows: list[StockImportRowPreview],
    master_key: str,
    skip_duplicates: bool,
    source_id: str,
) -> ImportConfirmResponse:
    """Shared execute for every stock parser (generic, Degiro, Trade Republic)."""
    from fastapi import HTTPException, status

    from services.stock_transaction import bulk_create_stock_transactions, overwrite_from_import

    errored = [r for r in rows if r.error]
    if errored:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{len(errored)} ligne(s) en erreur — corrigez ou retirez-les avant de confirmer",
        )
    missing_asset = [r for r in rows if r.needs_asset_key or (not r.asset_key and r.type in ("BUY", "SELL", "DIVIDEND"))]
    if missing_asset:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{len(missing_asset)} ligne(s) sans actif identifié (ISIN/symbole) — complétez-les avant de confirmer",
        )

    origin = csv_origin(source_id)
    create, replace, skipped = resolve_stock_rows(rows, _stored_rows(session, account_id, master_key), skip_duplicates)
    replaced = 0
    for row, target in replace:
        if overwrite_from_import(session, account_id, target, _StockItem(row), master_key, origin):
            replaced += 1
        else:
            skipped += 1
    created, changes = bulk_create_stock_transactions(
        session, account_id, [_StockItem(r) for r in create], master_key, origin=origin,
    )
    return ImportConfirmResponse(
        imported_count=len(created),
        skipped_duplicates=skipped,
        replaced_count=replaced,
        provisions_changed=len(changes),
    )


class StockImportParser(ImportParser):
    """Base class for stock parsers: shared row preview/execute plumbing.

    Subclasses implement :meth:`detect` and :meth:`parse` (CSV → rows).
    """

    category = ImportCategory.STOCK

    def parse(self, csv_content: str, options: dict) -> tuple[list[StockImportRowPreview], list[str]]:
        raise NotImplementedError

    def preview(
        self,
        session: Session,
        csv_content: str,
        options: dict,
        *,
        account_id: str | None = None,
        master_key: str | None = None,
    ) -> ImportPreviewResponse:
        rows, warnings = self.parse(csv_content, options)

        provisions = None
        if account_id and master_key:
            classify_stock_rows(rows, _stored_rows(session, account_id, master_key))
            provisions = _provision_preview(session, account_id, master_key, rows)

        return ImportPreviewResponse(
            source_id=self.source_id,
            category=self.category.value,
            total_rows=len(rows),
            duplicates_count=sum(1 for r in rows if r.status != "new"),
            error_rows=sum(1 for r in rows if r.error),
            warnings=warnings,
            stock_rows=rows,
            stock_provisions=provisions,
        )

    def execute(
        self,
        session: Session,
        account_id: str,
        payload: ImportConfirmRequest,
        master_key: str,
    ) -> ImportConfirmResponse:
        return execute_stock_rows(
            session, account_id, payload.stock_rows or [], master_key, payload.skip_duplicates, self.source_id
        )


@register
class GenericStockParser(StockImportParser):
    """Any broker CSV, mapped column by column by the user."""

    source_id = "generic_stock"
    label = "CSV générique (actions) avec mapping de colonnes"
    file_hint = "n'importe quel CSV de courtier (mapping manuel des colonnes)"
    supports_mapping = True
    # The columns of the former CSV import, which a file carrying them needs no mapping for.
    default_mapping = {
        "date": "executed_at",
        "type": "type",
        "asset": "asset_key",
        "quantity": "amount",
        "price": "price_per_unit",
        "fees": "fees",
        "notes": "notes",
    }
    template_csv = (
        "asset_key,type,amount,price_per_unit,fees,executed_at,notes\n"
        "US0378331005,BUY,10,150.50,2.99,2026-01-15T10:30:00,Premier achat\n"
        "US88160R1014,SELL,5,250.00,1.50,2026-01-20T14:00:00,\n"
        "EUR,DEPOSIT,1000,,2.50,2026-01-22T09:00:00,Dépôt net de frais\n"
    )

    def detect(self, csv_content: str) -> float:
        # Only a file already in the default columns: any other is mapped by hand.
        return 0.9 if header_has(csv_content, *self.default_mapping.values()) else 0.0

    def parse(self, csv_content: str, options: dict) -> tuple[list[StockImportRowPreview], list[str]]:
        return parse_stock_rows(csv_content, {**options, "mapping": options.get("mapping") or self.default_mapping})


# ── Generic CRYPTO parser ────────────────────────────────────

# A crypto gift is a whole operation (offered euros funding a BUY), chosen by
# hand in the form: a CSV row stands for one leg.
_CRYPTO_TYPES = {t.value for t in CryptoTransactionType if t is not CryptoTransactionType.GIFT}


@register
class GenericCryptoParser(CryptoImportParser):
    """Any exchange/wallet CSV, mapped column by column by the user."""

    source_id = "generic_crypto"
    label = "CSV générique (crypto) avec mapping de colonnes"
    file_hint = "n'importe quel CSV d'exchange ou de wallet (mapping manuel des colonnes)"
    supports_mapping = True

    def detect(self, csv_content: str) -> float:
        return 0.0  # never auto-detected

    def generate(self, csv_content, session=None, existing_fps=None, options: dict | None = None):
        options = options or {}
        mapping = options.get("mapping") or {}
        type_mapping = options.get("type_mapping") or {}
        date_format = options.get("date_format")
        decimal_separator = options.get("decimal_separator")

        lines, _warnings = read_rows(csv_content, options)
        buckets: list[tuple[datetime, list[MappedRow]]] = []

        for line in lines:
            executed_at = parse_generic_date(get_mapped(line, mapping, "date"), date_format)
            if executed_at is None:
                continue
            raw_type = get_mapped(line, mapping, "type")
            tx_type_str = map_type(raw_type, type_mapping, _CRYPTO_TYPES, default="BUY")
            if tx_type_str is None:
                continue
            asset = get_mapped(line, mapping, "asset").upper()
            quantity = parse_generic_decimal(get_mapped(line, mapping, "quantity"), decimal_separator)
            if not asset or quantity is None or quantity == 0:
                continue
            price = parse_generic_decimal(get_mapped(line, mapping, "price"), decimal_separator)

            tx_type = CryptoTransactionType(tx_type_str)
            is_eur = asset == "EUR"
            if is_eur:
                price = Decimal("1")

            rows = [MappedRow(
                operation=raw_type or tx_type_str,
                coin=asset,
                change=abs(quantity) if tx_type in CryptoTransactionType.credit_types() else -abs(quantity),
                tx_type=tx_type,
                asset_key=asset,
                amount=abs(quantity),
                price=price if price is not None else Decimal("0"),
            )]
            # A known unit price provides the EUR counterpart leg
            if price and price > 0 and not is_eur and tx_type in (
                CryptoTransactionType.BUY, CryptoTransactionType.SPEND,
            ):
                eur_total = abs(quantity) * price
                if tx_type == CryptoTransactionType.BUY:
                    rows.append(MappedRow(
                        operation=raw_type or tx_type_str, coin="EUR", change=-eur_total,
                        tx_type=CryptoTransactionType.SPEND, asset_key="EUR",
                        amount=eur_total, price=Decimal("1"),
                    ))
                else:
                    rows.append(MappedRow(
                        operation=raw_type or tx_type_str, coin="EUR", change=eur_total,
                        tx_type=CryptoTransactionType.DEPOSIT, asset_key="EUR",
                        amount=eur_total, price=Decimal("1"),
                    ))

            buckets.append((executed_at.replace(microsecond=0), rows))

        buckets.sort(key=lambda b: b[0])
        return build_crypto_preview(buckets, session=session, existing_fps=existing_fps)

    def preview(
        self,
        session: Session,
        csv_content: str,
        options: dict,
        *,
        account_id: str | None = None,
        master_key: str | None = None,
    ) -> ImportPreviewResponse:
        from services.imports.dedup import crypto_fingerprints

        existing_fps = None
        if account_id and master_key:
            existing_fps = crypto_fingerprints(session, account_id, master_key)

        crypto = self.generate(csv_content, session=session, existing_fps=existing_fps, options=options)
        return ImportPreviewResponse(
            source_id=self.source_id,
            category=self.category.value,
            total_rows=crypto.total_rows,
            duplicates_count=sum(1 for g in crypto.groups if g.is_duplicate),
            crypto=crypto,
        )
