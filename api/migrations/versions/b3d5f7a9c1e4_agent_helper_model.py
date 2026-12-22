"""agents.helper_model

Revision ID: b3d5f7a9c1e4
Revises: a2c4e6f8b0d3
Create Date: 2026-12-22 18:00:00.000000

The smaller model an agent's owner chose for its small side tasks
(kobo_api.helper_model), as a catalogue id. NULL on every row: an agent uses
its own model for them until its owner picks a helper.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'b3d5f7a9c1e4'
down_revision = 'a2c4e6f8b0d3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('agents', sa.Column('helper_model', sa.String(length=300), nullable=True))


def downgrade() -> None:
    op.drop_column('agents', 'helper_model')
