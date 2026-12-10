"""A network's role (lan, transit, loopback, wan, overlay) and shared sites, whose networks hosts
of every site can use (a mesh VPN).

Revision ID: 0051_network_role
Revises: 0050_host_prompt
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "0051_network_role"
down_revision = "0050_host_prompt"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "role" not in {c["name"] for c in insp.get_columns("network")}:
        with op.batch_alter_table("network") as b:
            b.add_column(sa.Column("role", sa.String(16), nullable=False, server_default="lan"))
    if "shared" not in {c["name"] for c in insp.get_columns("site")}:
        with op.batch_alter_table("site") as b:
            b.add_column(sa.Column("shared", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("site") as b:
        b.drop_column("shared")
    with op.batch_alter_table("network") as b:
        b.drop_column("role")
