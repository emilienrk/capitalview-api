"""align auth timestamps, uuid columns and refresh token index with the models

Revision ID: 8e590c341498
Revises: 781c16058978
Create Date: 2026-12-09 14:31:06.966679

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '8e590c341498'
down_revision: Union[str, None] = '781c16058978'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Naive TIMESTAMP columns the models declare as timezone-aware (SQLModel's
# UTCDateTime). Every write to them is datetime.now(timezone.utc), so the
# stored values are UTC and are read as such.
_AUTH_TIMESTAMPS = [
    ('api_tokens', 'last_used_at', True),
    ('api_tokens', 'expires_at', True),
    ('api_tokens', 'revoked_at', True),
    ('refresh_tokens', 'expires_at', False),
    ('totp_backup_codes', 'used_at', True),
    ('users', 'last_username_change', True),
    ('users', 'last_email_change', True),
    ('users', 'last_login', True),
]

# TEXT and VARCHAR are the same type in PostgreSQL: this only stops
# autogenerate from reporting them.
_UUID_COLUMNS = ['bank_account_links', 'bank_sessions', 'placement_accounts', 'placement_entries']


def upgrade() -> None:
    for table, column, nullable in _AUTH_TIMESTAMPS:
        op.alter_column(
            table, column,
            existing_type=sa.DateTime(),
            type_=sa.DateTime(timezone=True),
            existing_nullable=nullable,
            postgresql_using=f"{column} AT TIME ZONE 'UTC'",
        )
    for table in _UUID_COLUMNS:
        op.alter_column(table, 'uuid', existing_type=sa.TEXT(), type_=sa.String(), existing_nullable=False)
    # The column was renamed from token to token_hash; its index kept the old name.
    op.execute('ALTER INDEX ix_refresh_tokens_token RENAME TO ix_refresh_tokens_token_hash')


def downgrade() -> None:
    op.execute('ALTER INDEX ix_refresh_tokens_token_hash RENAME TO ix_refresh_tokens_token')
    for table in _UUID_COLUMNS:
        op.alter_column(table, 'uuid', existing_type=sa.String(), type_=sa.TEXT(), existing_nullable=False)
    for table, column, nullable in _AUTH_TIMESTAMPS:
        op.alter_column(
            table, column,
            existing_type=sa.DateTime(timezone=True),
            type_=sa.DateTime(),
            existing_nullable=nullable,
            postgresql_using=f"{column} AT TIME ZONE 'UTC'",
        )
