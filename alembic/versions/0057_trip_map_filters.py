"""Run·dere — the trip map's filters, remembered per person (D-256, YONDER-413).

- `users.trip_map_hidden`: the trip-map kinds the person turned off, as a JSON
  list of kind keys (app/trips/trip_map.py). NULL = everything shown.

SPEC-8 §16 planned 0057 for proposed times (YONDER-406) "renumbered if taken";
the trip map landed first, so proposals take the next number.

Revision ID: 0057
Revises: 0056
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}
    if "trip_map_hidden" not in cols:
        op.add_column("users", sa.Column(
            "trip_map_hidden", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")))


def downgrade() -> None:
    op.drop_column("users", "trip_map_hidden")
