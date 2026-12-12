"""add merged_into to bank recurring series

Revision ID: c453830c1771
Revises: 970a799e48ef
Create Date: 2026-12-12 18:49:49.462553

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'c453830c1771'
down_revision: Union[str, None] = '970a799e48ef'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('bank_recurring_series', sa.Column('merged_into_enc', sa.TEXT(), nullable=True))


def downgrade() -> None:
    op.drop_column('bank_recurring_series', 'merged_into_enc')
