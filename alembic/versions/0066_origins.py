"""Run·dere — where a row that came from another server came from (SPEC-14 §6.1).

`origins`: per person, the other server's id for a row and the local row it
became. Import uses it to add nothing the second time, a linked trip to update
its copy in place.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0066
Revises: 0065
"""
import sqlalchemy as sa
from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None

TABLE = "origins"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("via", sa.String(8), nullable=False),
        sa.Column("server_id", sa.String(36), nullable=False, server_default=""),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("origin_id", sa.String(64), nullable=False),
        sa.Column("local_id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "via", "server_id", "kind", "origin_id",
                            name="uq_origin"),
    )
    op.create_index(f"ix_{TABLE}_local_id", TABLE, ["local_id"])


def downgrade() -> None:
    op.drop_table(TABLE)
