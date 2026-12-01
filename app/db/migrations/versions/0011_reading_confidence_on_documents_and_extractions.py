"""reading confidence on documents and extractions

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-30 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0011'
down_revision: Union[str, Sequence[str], None] = '0010'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSONB = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql')


def upgrade() -> None:
    """Upgrade schema."""
    # Papers read before the gate have no confidence (NULL), like papers read by code: never low.
    for table in ('documents', 'extractions'):
        op.add_column(table, sa.Column('confidence', sa.Float(), nullable=True))
        op.add_column(table, sa.Column('unclear_fields', JSONB, server_default='[]', nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    for table in ('extractions', 'documents'):
        op.drop_column(table, 'unclear_fields')
        op.drop_column(table, 'confidence')
