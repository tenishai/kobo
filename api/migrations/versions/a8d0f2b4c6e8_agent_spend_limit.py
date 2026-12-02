"""agents.spend_limit_custom, agents.spend_limit: an agent's own monthly spend limit

Revision ID: a8d0f2b4c6e8
Revises: f6c8e0a2b4d6
Create Date: 2026-12-01 23:00:00.000000

Every row starts following the room's limit (`spend_limit_custom` false).
An admin sets an agent's own in the panel: true with a dollar amount, or
true with NULL for no limit on that agent (kobo_api.spend_limits).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'a8d0f2b4c6e8'
down_revision = 'f6c8e0a2b4d6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agents', sa.Column('spend_limit_custom', sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.add_column('agents', sa.Column('spend_limit', sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column('agents', 'spend_limit')
    op.drop_column('agents', 'spend_limit_custom')
