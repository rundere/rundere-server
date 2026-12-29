"""Run·dere — own Discover and packing on a linked trip (SPEC-14 §6.2, D-297).

`linked_trips.places`: where the person says they are going, and the dates they let a model
be told.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0079
Revises: 0077
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0079"
down_revision = "0077"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "places" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("linked_trips")}:
        op.add_column("linked_trips",
                      sa.Column("places", sa.JSON().with_variant(JSONB(), "postgresql")))


def downgrade() -> None:
    op.drop_column("linked_trips", "places")
