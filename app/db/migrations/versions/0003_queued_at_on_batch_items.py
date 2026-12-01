"""queued_at on batch items (step 5d: the sweeper)

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-23

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = '0003'
down_revision: Union[str, Sequence[str], None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Rows that already exist get "now": a file of an old batch still queued is re-sent one
    # SWEEP_AFTER_S after this migration, not at once.
    op.add_column('batch_items', sa.Column('queued_at', sa.DateTime(timezone=True),
                                           server_default=sa.text('now()'), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('batch_items', 'queued_at')
