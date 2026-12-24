"""Run·dere — people on other servers who were invited to a trip (SPEC-14 §5.1, D-272).

`trip_links`: an invitation, then a link, then a mark that it ended. Codes and
credentials are stored as hashes only.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0071
Revises: 0070
"""
import sqlalchemy as sa
from alembic import op

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None

TABLE = "trip_links"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("trip_id", sa.String(36)),
        sa.Column("role", sa.String(16)),
        sa.Column("details", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("name", sa.String(128)),
        sa.Column("traveler_id", sa.Integer()),
        sa.Column("code_hash", sa.String(64)),
        sa.Column("code_expires_at", sa.DateTime(timezone=True)),
        sa.Column("credential_hash", sa.String(64)),
        sa.Column("guest_name", sa.String(128)),
        sa.Column("guest_server_id", sa.String(64)),
        sa.Column("guest_server", sa.String(255)),
        sa.Column("created_by", sa.String(36)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("joined_at", sa.DateTime(timezone=True)),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("trip_id", "traveler_id", name="uq_trip_link_traveler"),
    )
    op.create_index(f"ix_{TABLE}_trip_id", TABLE, ["trip_id"])
    for col in ("code_hash", "credential_hash"):
        op.create_index(f"ix_{TABLE}_{col}", TABLE, [col], unique=True)


def downgrade() -> None:
    op.drop_table(TABLE)
