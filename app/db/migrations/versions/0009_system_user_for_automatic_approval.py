"""system user for automatic approval

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-25 10:40:00

Step 7f: decide() looks every decider up in `users`; the automatic approval of clean shipments decides as
`system`, with its own role and its own narrow rule (app/rules/authority.py). Data only, no schema change.
"""
from typing import Sequence, Union

from alembic import op

revision: str = '0009'
down_revision: Union[str, Sequence[str], None] = '0008'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""INSERT INTO users (name, display, role)
                  VALUES ('system', 'CrossExam (automatic approval of clean shipments)', 'system')
                  ON CONFLICT (name) DO NOTHING""")


def downgrade() -> None:
    # its decisions and audit rows keep the name; only the user row goes
    op.execute("DELETE FROM users WHERE name = 'system'")
