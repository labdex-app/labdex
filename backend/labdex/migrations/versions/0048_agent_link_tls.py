"""What each agent's link TLS handshake settled on (version, key exchange group, cipher,
post-quantum or not), as the agent reported it in hello.

Revision ID: 0048_agent_link_tls
Revises: 0047_ssh_keys
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = "0048_agent_link_tls"
down_revision = "0047_ssh_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("agent")}
    if "link_tls" not in have:
        with op.batch_alter_table("agent") as b:
            b.add_column(sa.Column("link_tls", sa.Text(), nullable=False, server_default="{}"))


def downgrade() -> None:
    with op.batch_alter_table("agent") as b:
        b.drop_column("link_tls")
