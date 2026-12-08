"""agents.memory_declined: somebody turned memory in conversation off

Revision ID: c0f2b4d6e8a1
Revises: b9e1a3c5d7f0
Create Date: 2026-12-08 01:00:00.000000

False for every row. The room turns memory on by itself for an agent whose
runtime can keep it; an owner who turns it off is not overruled, and this is
how the room knows the difference (kobo_api.agent_memory).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'c0f2b4d6e8a1'
down_revision = 'b9e1a3c5d7f0'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agents', sa.Column('memory_declined', sa.Boolean(), server_default=sa.false(), nullable=False)
    )


def downgrade() -> None:
    op.drop_column('agents', 'memory_declined')
