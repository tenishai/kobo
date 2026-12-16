"""agents.context_percent_custom, agents.context_percent, agents.context_written

Revision ID: b9e1a3c5d7f0
Revises: e2b4d6f8a0c3
Create Date: 2026-12-16 20:00:00.000000

How much of its model's limit an agent's long task may fill before the
oldest results are trimmed (kobo_api.context_use). Every row starts on the
room's setting (`context_percent_custom` false) with nothing written into
its bundle yet (`context_written` NULL).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'b9e1a3c5d7f0'
down_revision = 'e2b4d6f8a0c3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agents', sa.Column('context_percent_custom', sa.Boolean(), server_default=sa.false(), nullable=False)
    )
    op.add_column('agents', sa.Column('context_percent', sa.Integer(), nullable=True))
    op.add_column('agents', sa.Column('context_written', sa.String(length=40), nullable=True))


def downgrade() -> None:
    op.drop_column('agents', 'context_written')
    op.drop_column('agents', 'context_percent')
    op.drop_column('agents', 'context_percent_custom')
