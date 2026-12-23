"""Run·dere — a person's preferences count on a trip after their yes (D-289).

`trip_travelers.prefs_yes_at` and `prefs_no_at`. Both NULL = not answered.

Everyone with a login who is already on a trip stays counted, as they were until
now. A traveller without one has no answer: they count anyway, and are asked if
they get a login.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have these). The backfill runs only when this adds
the column: a second one would turn a "no", or no answer, into a yes.

Revision ID: 0070
Revises: 0067
"""
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0070"
down_revision = "0067"
branch_labels = None
depends_on = None


def _when(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True))


def upgrade() -> None:
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("trip_travelers")}
    if "prefs_no_at" not in have:
        op.add_column("trip_travelers", _when("prefs_no_at"))
    if "prefs_yes_at" not in have:
        op.add_column("trip_travelers", _when("prefs_yes_at"))
        roster = sa.table("trip_travelers", sa.column("traveler_id", sa.Integer),
                          sa.column("prefs_yes_at", sa.DateTime(timezone=True)))
        users = sa.table("users", sa.column("traveler_id", sa.Integer))
        op.execute(roster.update().where(roster.c.traveler_id.in_(
            sa.select(users.c.traveler_id).where(users.c.traveler_id.isnot(None))))
            .values(prefs_yes_at=datetime.now(timezone.utc)))


def downgrade() -> None:
    for name in ("prefs_yes_at", "prefs_no_at"):
        op.drop_column("trip_travelers", name)
