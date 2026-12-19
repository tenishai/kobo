"""room_repos

Revision ID: d8a0c2e4f6b1
Revises: c7f9b1d3e5a8
Create Date: 2026-12-19 03:00:00.000000

The repositories the room keeps itself (kobo_api.room_repos): an agent's
files, for a room with no git host. One row is one repository, as a git
bundle, with its head commit and the last head handed to whatever runs the
agent.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'd8a0c2e4f6b1'
down_revision = 'c7f9b1d3e5a8'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'room_repos',
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('head', sa.String(length=64), nullable=False),
        sa.Column('bundle', sa.LargeBinary(), nullable=False),
        sa.Column('delivered_head', sa.String(length=64), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('name'),
    )


def downgrade() -> None:
    op.drop_table('room_repos')
