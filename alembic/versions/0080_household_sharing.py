"""Run·dere — sharing new trips with your household (SPEC-16 §4, D-300).

- `trip_members.via_household`: a share made because the owner shares with their
  household. It ends when either of them leaves.
- `household_members.shares_since`/`shares_with`: whether, and since when, this person
  shares their new trips with this household. Empty is off, for everyone.
- `household_members.invited_by`/`joined_with` and `household_invites.made_with`: who let
  someone in, and how sure that is (SPEC-17 §3.2).

Going back deletes the shares made for a household: without the mark they would stay
for good, as if the owner had made them by hand.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have these).

Revision ID: 0080
Revises: 0077
"""
import sqlalchemy as sa
from alembic import op

revision = "0080"
down_revision = "0077"
branch_labels = None
depends_on = None

COLUMNS = {
    "trip_members": lambda: [
        sa.Column("via_household", sa.Boolean(), nullable=False, server_default=sa.false())],
    "household_members": lambda: [
        sa.Column("invited_by", sa.String(36)), sa.Column("joined_with", sa.String(8)),
        sa.Column("shares_since", sa.DateTime(timezone=True)),
        sa.Column("shares_with", sa.String(8))],
    "household_invites": lambda: [sa.Column("made_with", sa.String(8))],
}


# Whoever made themself a manager started the household: nobody let them in.
FOUNDERS = ("UPDATE household_members SET joined_with = 'step' "
            "WHERE role = 'manager' AND manager_by = user_id")


def _has(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, columns in COLUMNS.items():
        there = _has(table)
        for column in columns():
            if column.name not in there:
                op.add_column(table, column)
                if column.name == "joined_with":        # once: later runs know better
                    op.execute(sa.text(FOUNDERS))


def downgrade() -> None:
    if "via_household" in _has("trip_members"):
        op.execute(sa.text("DELETE FROM trip_members WHERE via_household"))
    for table, columns in COLUMNS.items():
        there = _has(table)
        with op.batch_alter_table(table) as batch:
            for column in columns():
                if column.name in there:
                    batch.drop_column(column.name)
