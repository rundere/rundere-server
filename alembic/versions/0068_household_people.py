"""Run·dere — people without a login in a household (SPEC-16 §6).

`traveler_identities.household_id`: the household a person without a login
belongs to. `trip_travelers.awaiting_owner`: their new account waits for the
trip's owner before it opens that trip. Nobody is in either state yet, so there
is nothing to fill in.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have these).

Revision ID: 0068
Revises: 0070
"""
import sqlalchemy as sa
from alembic import op

revision = "0068"
down_revision = "0070"
branch_labels = None
depends_on = None

INDEX = "ix_traveler_identities_household_id"


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "household_id" not in _cols("traveler_identities"):
        op.add_column("traveler_identities", sa.Column("household_id", sa.String(36)))
    if INDEX not in {i["name"] for i in
                     sa.inspect(op.get_bind()).get_indexes("traveler_identities")}:
        op.create_index(INDEX, "traveler_identities", ["household_id"])
    if "awaiting_owner" not in _cols("trip_travelers"):
        op.add_column("trip_travelers", sa.Column(
            "awaiting_owner", sa.Boolean, nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("trip_travelers", "awaiting_owner")
    op.drop_index(INDEX, table_name="traveler_identities")
    op.drop_column("traveler_identities", "household_id")
