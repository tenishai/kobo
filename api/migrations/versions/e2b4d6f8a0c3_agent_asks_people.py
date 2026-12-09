"""agents.asks_people: whether the agent's bundle lets it ask a person

Revision ID: e2b4d6f8a0c3
Revises: d1a3c5e7f9b2
Create Date: 2026-12-09 12:00:00.000000

False for every row. The room writes the runtime's question tool into an
agent's bundle where it knows the runtime has it, and this is what it last
wrote, so the nightly pass only touches an agent that still lacks it
(kobo_api.agent_ask).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'e2b4d6f8a0c3'
down_revision = 'd1a3c5e7f9b2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agents', sa.Column('asks_people', sa.Boolean(), server_default=sa.false(), nullable=False)
    )


def downgrade() -> None:
    op.drop_column('agents', 'asks_people')
