"""Run·dere — a booking's price into the trip's Costs (D-263; YONDER-422).

- `trip_expenses.source_key`, `trip_budget_items.source_key`: the booking a
  cost was logged from ("<booking key>#paid" / "#plan"), so a re-sent or amended
  confirmation finds the cost it logged instead of adding another.
- `source_sig` on both: a fingerprint of the amount, currency and title as
  logged. A cost whose values no longer match was changed by hand, and an
  amendment leaves it alone.
- `trip_budget_items.due_on` (YYYY-MM-DD): when a booking's balance is due.

Revision ID: 0061
Revises: 0060
"""
import sqlalchemy as sa
from alembic import op

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table in ("trip_expenses", "trip_budget_items"):
        have = _cols(table)
        if "source_key" not in have:
            op.add_column(table, sa.Column("source_key", sa.String(200)))
            op.create_index(f"ix_{table}_source_key", table, ["source_key"])
        if "source_sig" not in have:
            op.add_column(table, sa.Column("source_sig", sa.String(64)))
    if "due_on" not in _cols("trip_budget_items"):
        op.add_column("trip_budget_items", sa.Column("due_on", sa.String(10)))


def downgrade() -> None:
    op.drop_column("trip_budget_items", "due_on")
    for table in ("trip_budget_items", "trip_expenses"):
        op.drop_column(table, "source_sig")
        op.drop_index(f"ix_{table}_source_key", table_name=table)
        op.drop_column(table, "source_key")
