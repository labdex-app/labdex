"""A host's own prompt label and colour (empty: the prompt_label setting and the zone's colour).

Revision ID: 0050_host_prompt
Revises: 0049_agent_cert_pinned
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "0050_host_prompt"
down_revision = "0049_agent_cert_pinned"
branch_labels = None
depends_on = None


def upgrade() -> None:
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("host")}
    with op.batch_alter_table("host") as b:
        if "prompt_label" not in have:
            b.add_column(sa.Column("prompt_label", sa.String(120), nullable=False, server_default=""))
        if "prompt_colour" not in have:
            b.add_column(sa.Column("prompt_colour", sa.String(7), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("host") as b:
        b.drop_column("prompt_colour")
        b.drop_column("prompt_label")
