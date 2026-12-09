"""add origin to stock and crypto transactions

Revision ID: 970a799e48ef
Revises: 8e590c341498
Create Date: 2026-12-09 20:10:38.165768

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '970a799e48ef'
down_revision: Union[str, None] = '8e590c341498'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Encrypted with each user's key, so existing rows cannot be filled in here:
    # NULL reads as an unknown origin.
    op.add_column('stock_transactions', sa.Column('origin_enc', sa.TEXT(), nullable=True))
    op.add_column('crypto_transactions', sa.Column('origin_enc', sa.TEXT(), nullable=True))


def downgrade() -> None:
    op.drop_column('crypto_transactions', 'origin_enc')
    op.drop_column('stock_transactions', 'origin_enc')
