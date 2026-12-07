"""agents.memory_on: whether the agent keeps memory in conversation

Revision ID: b9e1a3c5d7f0
Revises: a8d0f2b4c6e8
Create Date: 2026-12-07 22:00:00.000000

Off for every row. An owner turns it on from the agent's page, which writes
the runtime's memory switches into the agent's bundle (kobo_api.agent_memory).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'b9e1a3c5d7f0'
down_revision = 'a8d0f2b4c6e8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agents', sa.Column('memory_on', sa.Boolean(), server_default=sa.false(), nullable=False)
    )


def downgrade() -> None:
    op.drop_column('agents', 'memory_on')
