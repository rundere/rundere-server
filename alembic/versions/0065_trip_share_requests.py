"""Run·dere — asking to share a trip with someone you don't know here (D-285).

`trip_share_requests`: the exact username or email a trip's owner typed, and the
account it matched, if any. The other person accepts before they see anything.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0065
Revises: 0064
"""
import sqlalchemy as sa
from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

TABLE = "trip_share_requests"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("trip_id", sa.String(36), nullable=False),
        sa.Column("requested_by", sa.String(36), nullable=False),
        sa.Column("user_id", sa.String(36)),
        sa.Column("typed", sa.String(255), nullable=False),
        sa.Column("answer", sa.String(16)),
        sa.Column("cancelled_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("trip_id", "typed", name="uq_trip_share_request"),
    )
    for col in ("trip_id", "requested_by", "user_id", "expires_at"):
        op.create_index(f"ix_{TABLE}_{col}", TABLE, [col])


def downgrade() -> None:
    op.drop_table(TABLE)
