"""skill_source_listings, skill_source_previews, agents.skills_checked_at: skills pages open from the room's own copy

Revision ID: a2c4e6f8b0d3
Revises: e9b1d3f5a7c2
Create Date: 2026-12-21 18:00:00.000000

The admin Skills page read every public source's whole archive inside the
request, and kept what it read in one process's memory. The room now keeps
each source's listing in `skill_source_listings` (what the page shows, the
commit it was read at, the host's ETag for the next read, a revision that
moves when the entries change) and each skill's instructions and file names
in `skill_source_previews`, both written by a periodic read. Every instance
serves the page from those rows.

An agent's Skills tab cloned the agent's repository inside the request. It
now answers from `agents.skills`, and a check against the repository runs
behind it: `agents.skills_checked_at` is when the list was last set against
the files, `agents.skills_check_tried_at` when a check was last started,
which is also how one instance claims it. NULL for every row: never checked,
so the first look at an agent's Skills tab starts one.

Both tables are new and both columns are nullable. Nothing existing changes.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

# revision identifiers, used by Alembic.
revision = 'a2c4e6f8b0d3'
down_revision = 'e9b1d3f5a7c2'
branch_labels = None
depends_on = None

_BODY = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        'skill_source_listings',
        sa.Column('source_id', sa.String(length=1000), nullable=False),
        sa.Column('spec', sa.String(length=1000), nullable=False),
        sa.Column('commit', sa.String(length=64), nullable=False),
        sa.Column('etag', sa.String(length=300), nullable=False),
        sa.Column('entries', _BODY, nullable=False),
        sa.Column('count', sa.Integer(), nullable=False),
        sa.Column('revision', sa.BigInteger(), nullable=False),
        sa.Column('read_at', sa.DateTime(), nullable=True),
        sa.Column('tried_at', sa.DateTime(), nullable=True),
        sa.Column('reading_since', sa.DateTime(), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('source_id'),
    )
    op.create_table(
        'skill_source_previews',
        sa.Column('source_id', sa.String(length=1000), nullable=False),
        sa.Column('path', sa.String(length=1000), nullable=False),
        sa.Column('text', sa.Text(), nullable=False),
        sa.Column('files', _BODY, nullable=False),
        sa.PrimaryKeyConstraint('source_id', 'path'),
    )
    op.add_column('agents', sa.Column('skills_checked_at', sa.DateTime(), nullable=True))
    op.add_column('agents', sa.Column('skills_check_tried_at', sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column('agents', 'skills_check_tried_at')
    op.drop_column('agents', 'skills_checked_at')
    op.drop_table('skill_source_previews')
    op.drop_table('skill_source_listings')
