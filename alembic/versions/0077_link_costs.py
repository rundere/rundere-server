"""Run·dere — a traveller reads their costs on a linked trip (SPEC-14 §4, D-298).

`linked_trips.costs` (guest): what the host sent of them. A copy made before this gets
them at its next refresh: the host's answer has another ETag once it holds them.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0077
Revises: 0073
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0077"
down_revision = "0073"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "costs" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("linked_trips")}:
        op.add_column("linked_trips",
                      sa.Column("costs", sa.JSON().with_variant(JSONB(), "postgresql")))


def downgrade() -> None:
    op.drop_column("linked_trips", "costs")
