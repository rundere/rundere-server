"""Run·dere — cancelled timeline items and trips (D-268, D-269; YONDER-435/436).

- `trip_activities.cancelled_at`, `cancelled_by`, `cancel_reason`: an item the
  person cancelled by hand. It stays on the timeline and counts for nothing.
- `trips.cancelled_at`, `cancelled_by`, `cancel_reason`: a trip called off, kept
  whole. NULL = not cancelled.

Nothing is backfilled. Safe to run again, and on a fresh database (the baseline
is built from the current models, which already have these).

Revision ID: 0063
Revises: 0062
"""
import sqlalchemy as sa
from alembic import op

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None

TABLES = ("trip_activities", "trips")
COLUMNS = (("cancelled_at", lambda: sa.DateTime(timezone=True)),
           ("cancelled_by", lambda: sa.String(36)),
           ("cancel_reason", lambda: sa.String(300)))


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table in TABLES:
        have = _cols(table)
        for name, make in COLUMNS:
            if name not in have:
                op.add_column(table, sa.Column(name, make()))


def downgrade() -> None:
    for table in TABLES:
        for name, _ in reversed(COLUMNS):
            op.drop_column(table, name)
