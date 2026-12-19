"""slack_relay_apps.oauth_return_to: where an install sends the person back to

Revision ID: e9b1d3f5a7c2
Revises: d8a0c2e4f6b1
Create Date: 2026-12-19 21:00:00.000000

A room with no sign-in can be open at a local address while Slack reaches it
at a public one that carries only Slack's paths. The install callback
answers on the public address, so the person landed on a page it does not
serve. The room now keeps the address they pressed Install from beside the
install nonce and sends them back to it. NULL for every row: the callback
stays on the address it answered on, as before.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'e9b1d3f5a7c2'
down_revision = 'd8a0c2e4f6b1'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('slack_relay_apps', sa.Column('oauth_return_to', sa.String(length=200), nullable=True))


def downgrade() -> None:
    op.drop_column('slack_relay_apps', 'oauth_return_to')
