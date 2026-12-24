"""Run·dere — a person's preferences count on a trip after their yes (D-289).

`trip_travelers.prefs_yes_at` and `prefs_no_at`. Both NULL = not answered.
`traveler_identities.profile_user_id`: the account whose own discovery profile
it is (a soft link).

Everyone with a login who is already on a trip stays counted, as they were until
now. A traveller without one has no answer: they count anyway, and are asked if
they get a login. Every traveller with an account now has their
profile marked as that account's; accounts unlinked before this left no trace to
go by. Where two accounts share one traveller it stays both of theirs, unmarked.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have these). Each backfill runs only when this adds
its column: a second one would turn a "no", or no answer, into a yes.

**A downgrade loses every answer.** It drops the columns, and 5.2 counts everyone.
Upgrading again can't tell who had said no: everyone with a login on a trip then
counts, whatever they answered. Restore a backup instead of going down and up.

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


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    users = sa.table("users", sa.column("id", sa.String), sa.column("traveler_id", sa.Integer))
    linked = sa.select(users.c.traveler_id).where(users.c.traveler_id.isnot(None))
    if "profile_user_id" not in _cols("traveler_identities"):
        op.add_column("traveler_identities", sa.Column("profile_user_id", sa.String(36)))
        people = sa.table("traveler_identities", sa.column("id", sa.Integer),
                          sa.column("profile_user_id", sa.String))
        account = (sa.select(sa.func.min(users.c.id)).where(users.c.traveler_id == people.c.id)
                   .having(sa.func.count() == 1).scalar_subquery())
        op.execute(people.update().where(people.c.id.in_(linked)).values(profile_user_id=account))
    have = _cols("trip_travelers")
    if "prefs_no_at" not in have:
        op.add_column("trip_travelers", _when("prefs_no_at"))
    if "prefs_yes_at" not in have:
        op.add_column("trip_travelers", _when("prefs_yes_at"))
        roster = sa.table("trip_travelers", sa.column("traveler_id", sa.Integer),
                          sa.column("prefs_yes_at", sa.DateTime(timezone=True)))
        op.execute(roster.update().where(roster.c.traveler_id.in_(linked))
                   .values(prefs_yes_at=datetime.now(timezone.utc)))


def downgrade() -> None:
    for name in ("prefs_yes_at", "prefs_no_at"):
        op.drop_column("trip_travelers", name)
    op.drop_column("traveler_identities", "profile_user_id")
