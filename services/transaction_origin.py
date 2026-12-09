"""Where a stock or crypto transaction comes from.

Rules: docs/stock-ledger.md — O1. Stored encrypted (`origin_enc`): a parser's
name tells the broker, which is encrypted everywhere else. NULL on the rows
stored before the column existed: their origin is unknown.
"""

from models.stock import StockTransaction
from services.encryption import decrypt_data, encrypt_data

ORIGIN_MANUAL = "manual"
ORIGIN_BULK = "bulk"
ORIGIN_PHOTO = "photo"
ORIGIN_AUTO_PROVISION = "auto_provision"
_CSV_PREFIX = "csv:"

# What a bulk route may be told it receives; anything else is refused.
BULK_ORIGINS = (ORIGIN_BULK, ORIGIN_PHOTO)


def csv_origin(source_id: str) -> str:
    return f"{_CSV_PREFIX}{source_id}"


def encrypt_origin(origin: str | None, master_key: str) -> str | None:
    return encrypt_data(origin, master_key) if origin else None


def read_origin(row, master_key: str) -> str | None:
    """The row's origin. A provision written before the column existed is
    still known as one by its flag."""
    if row.origin_enc:
        return decrypt_data(row.origin_enc, master_key)
    # On a crypto row the flag marks a leg of a group, not a provision.
    if isinstance(row, StockTransaction) and row.is_auto_provision:
        return ORIGIN_AUTO_PROVISION
    return None
