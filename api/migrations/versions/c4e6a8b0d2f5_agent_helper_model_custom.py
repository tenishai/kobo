"""agents.helper_model_custom

Revision ID: c4e6a8b0d2f5
Revises: b3d5f7a9c1e4
Create Date: 2026-12-22 22:00:00.000000

Whether an agent's helper model is its owner's own choice
(kobo_api.helper_model). False is an agent that follows the room's default
helper. An agent that already has a helper keeps it as its own choice: the
room cannot tell a helper its owner picked from one it took at birth.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'c4e6a8b0d2f5'
down_revision = 'b3d5f7a9c1e4'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        'agents',
        sa.Column('helper_model_custom', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    agents = sa.table('agents', sa.column('helper_model', sa.String()), sa.column('helper_model_custom', sa.Boolean()))
    op.execute(agents.update().where(agents.c.helper_model.isnot(None)).values(helper_model_custom=True))


def downgrade() -> None:
    op.drop_column('agents', 'helper_model_custom')
