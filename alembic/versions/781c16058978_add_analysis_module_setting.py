"""add analysis module setting

Revision ID: 781c16058978
Revises: c4775602b950
Create Date: 2026-12-09 13:21:19.325599

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '781c16058978'
down_revision: Union[str, None] = 'c4775602b950'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Off for everyone, existing users included: the analysis page is opt-in
    # while it is in beta.
    op.add_column(
        'user_settings',
        sa.Column('analysis_module_enabled', sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('user_settings', 'analysis_module_enabled')
