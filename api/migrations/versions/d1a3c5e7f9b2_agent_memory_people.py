"""agents.memory_people: who the room last named in the agent's bundle

Revision ID: d1a3c5e7f9b2
Revises: c0f2b4d6e8a1
Create Date: 2026-12-08 12:00:00.000000

NULL for every row. The room writes into an agent's bundle who can set what
it always keeps in mind, and this is the list it last wrote, so the nightly
pass only touches an agent whose owner or managers changed
(kobo_api.agent_memory).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'd1a3c5e7f9b2'
down_revision = 'c0f2b4d6e8a1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('agents', sa.Column('memory_people', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('agents', 'memory_people')
