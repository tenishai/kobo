"""agents.tools_on_demand, agents.tools_on_demand_written

Revision ID: d5f7a9c1e3b6
Revises: c4e6a8b0d2f5
Create Date: 2026-12-22 23:30:00.000000

Tools opened on demand (kobo_api.tools_on_demand). `tools_on_demand` is the
switch on an agent's Harness tab: true for every agent, the ones already
there included, until its owner turns it off. `tools_on_demand_written` is
what the room last wrote into the agent's bundle for it, as JSON; NULL is
nothing written, which is every agent until the room's pass reaches it.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'd5f7a9c1e3b6'
down_revision = 'c4e6a8b0d2f5'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agents',
        sa.Column('tools_on_demand', sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.add_column('agents', sa.Column('tools_on_demand_written', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('agents', 'tools_on_demand_written')
    op.drop_column('agents', 'tools_on_demand')
