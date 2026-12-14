"""drop duplicate asset purchase points

An asset created with a purchase price and date but no estimate got its
purchase point written twice, same date and value. Keeps one per asset: the
most recently updated, in case the user edited one of them.

Revision ID: fee9dc5be683
Revises: c453830c1771
Create Date: 2026-12-14 13:27:44.491496

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'fee9dc5be683'
down_revision: Union[str, None] = 'c453830c1771'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        DELETE FROM asset_valuations
        WHERE uuid IN (
            SELECT uuid FROM (
                SELECT uuid, row_number() OVER (
                    PARTITION BY asset_uuid ORDER BY updated_at DESC, uuid
                ) AS rank
                FROM asset_valuations
                WHERE source = 'asset_create_purchase'
            ) ranked
            WHERE rank > 1
        )
        """
    )


def downgrade() -> None:
    # The rows dropped were copies: nothing to restore.
    pass
