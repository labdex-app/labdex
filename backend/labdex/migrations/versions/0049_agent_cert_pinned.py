"""Sticky client certificates: an agent that linked with its certificate once must present it on
every link (agent_pki.check). And the install's default for LABDEX_AGENT_MTLS: required on a new
install, optional on one that already has agents, so the upgrade locks none of them out.

Revision ID: 0049_agent_cert_pinned
Revises: 0048_agent_link_tls
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "0049_agent_cert_pinned"
down_revision = "0048_agent_link_tls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    have = {c["name"] for c in sa.inspect(bind).get_columns("agent")}
    if "cert_pinned" not in have:
        with op.batch_alter_table("agent") as b:
            b.add_column(sa.Column("cert_pinned", sa.Boolean(), nullable=False, server_default=sa.false()))
    # agents whose live link presented the certificate have shown that their path passes it on
    bind.execute(sa.text("UPDATE agent SET cert_pinned = :t WHERE link_cert = :t AND cert_sha256 != ''"), {"t": True})
    if bind.execute(sa.text("SELECT COUNT(*) FROM agent")).scalar():
        exists = bind.execute(sa.text("SELECT COUNT(*) FROM setting WHERE key = 'agent_mtls_default'")).scalar()
        if not exists:
            bind.execute(sa.text("INSERT INTO setting (key, value) VALUES ('agent_mtls_default', 'optional')"))


def downgrade() -> None:
    with op.batch_alter_table("agent") as b:
        b.drop_column("cert_pinned")
    op.execute("DELETE FROM setting WHERE key = 'agent_mtls_default'")
