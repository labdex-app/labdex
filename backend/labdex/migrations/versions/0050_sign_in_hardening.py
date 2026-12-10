"""Sign-in and secrets hardening: server-side sessions, two-factor sign-in, a forced password
change for the bootstrap administrator, API tokens that may reveal secrets only when asked for,
and the key pair backups are encrypted to.

Revision ID: 0050_sign_in_hardening
Revises: 0049_agent_cert_pinned
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "0050_sign_in_hardening"
down_revision = "0049_agent_cert_pinned"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("user")}
    with op.batch_alter_table("user") as b:
        if "mfa" not in have:
            b.add_column(sa.Column("mfa", sa.Text(), nullable=True))
        if "must_change_password" not in have:
            b.add_column(sa.Column("must_change_password", sa.Boolean(), nullable=False, server_default=sa.false()))
    if "secrets" not in {c["name"] for c in insp.get_columns("api_token")}:
        with op.batch_alter_table("api_token") as b:
            # tokens made before this could reveal secrets; they keep that until they are replaced
            b.add_column(sa.Column("secrets", sa.Boolean(), nullable=False, server_default=sa.true()))
    vk = {c["name"] for c in insp.get_columns("vault_key")}
    with op.batch_alter_table("vault_key") as b:
        if "backup_public" not in vk:
            b.add_column(sa.Column("backup_public", sa.Text(), nullable=True))
        if "backup_private" not in vk:
            b.add_column(sa.Column("backup_private", sa.Text(), nullable=True))
    if "user_session" not in insp.get_table_names():
        op.create_table(
            "user_session",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True),
            sa.Column("sid_hash", sa.String(96), nullable=False, unique=True),
            sa.Column("via", sa.String(16), nullable=False, server_default="password"),
            sa.Column("mfa", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("ip", sa.String(64), nullable=False, server_default=""),
            sa.Column("agent", sa.String(256), nullable=False, server_default=""),
            sa.Column("reauth_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("last_seen_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("user_session")
    with op.batch_alter_table("vault_key") as b:
        b.drop_column("backup_private")
        b.drop_column("backup_public")
    with op.batch_alter_table("api_token") as b:
        b.drop_column("secrets")
    with op.batch_alter_table("user") as b:
        b.drop_column("must_change_password")
        b.drop_column("mfa")
