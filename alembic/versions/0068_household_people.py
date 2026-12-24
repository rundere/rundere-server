"""Run·dere — people without a login in a household (SPEC-16 §6).

`traveler_identities.household_id`: the household a person without a login
belongs to. The rule that a name is used once per owner no longer covers them.
`trip_travelers.awaiting_owner`: their new account waits for the trip's owner
before it opens that trip; `roster_waits` keeps that when they are taken off it.
`users.requested_household_id`: the household an account asks to be linked in.
Nobody is in any of these states yet, so there is nothing to fill in.

**A downgrade takes the people who wait off their trips.** 5.2 would show those
trips to accounts their owners never agreed to. Requests waiting for a household's
manager are dropped, because 5.2 would show them to the admins.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have these).

Revision ID: 0068
Revises: 0071
"""
import sqlalchemy as sa
from alembic import op

revision = "0068"
down_revision = "0071"
branch_labels = None
depends_on = None

INDEX = "ix_traveler_identities_household_id"
NAMES = "uq_traveler_identities_owner_name"


def _insp():
    return sa.inspect(op.get_bind())


def _cols(table: str) -> set[str]:
    return {c["name"] for c in _insp().get_columns(table)}


def _names_index(where: str | None) -> None:
    if NAMES in {i["name"] for i in _insp().get_indexes("traveler_identities")}:
        op.drop_index(NAMES, table_name="traveler_identities")
    only = sa.text(where) if where else None
    op.create_index(NAMES, "traveler_identities", ["owner_id", "display_name"], unique=True,
                    sqlite_where=only, postgresql_where=only)


def upgrade() -> None:
    if "household_id" not in _cols("traveler_identities"):
        op.add_column("traveler_identities", sa.Column("household_id", sa.String(36)))
    if INDEX not in {i["name"] for i in _insp().get_indexes("traveler_identities")}:
        op.create_index(INDEX, "traveler_identities", ["household_id"])
    _names_index("household_id IS NULL")
    if "awaiting_owner" not in _cols("trip_travelers"):
        op.add_column("trip_travelers", sa.Column(
            "awaiting_owner", sa.Boolean, nullable=False, server_default="0"))
    if "requested_household_id" not in _cols("users"):
        op.add_column("users", sa.Column("requested_household_id", sa.String(36)))
    if not _insp().has_table("roster_waits"):
        op.create_table(
            "roster_waits",
            sa.Column("owner_id", sa.String(36), primary_key=True),
            sa.Column("traveler_id", sa.Integer, primary_key=True, autoincrement=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))


def downgrade() -> None:
    # Their tags on the trip's activities go with them, as when someone is taken off.
    op.execute("""
        DELETE FROM trip_activity_travelers WHERE EXISTS (
            SELECT 1 FROM trip_activities a JOIN trip_travelers t ON t.trip_id = a.trip_id
            WHERE a.id = trip_activity_travelers.activity_id
              AND t.traveler_id = trip_activity_travelers.traveler_id AND t.awaiting_owner)""")
    op.execute("DELETE FROM trip_travelers WHERE awaiting_owner")
    op.execute("UPDATE users SET requested_traveler_id = NULL, link_requested_at = NULL "
               "WHERE requested_household_id IS NOT NULL OR requested_traveler_id IS NULL")
    op.drop_table("roster_waits")
    op.drop_column("users", "requested_household_id")
    op.drop_column("trip_travelers", "awaiting_owner")
    # Two people of one owner can share a name in a household; not after this.
    op.execute("""
        UPDATE traveler_identities SET display_name =
            substr(display_name, 1, 110) || ' (' || id || ')'
        WHERE household_id IS NOT NULL AND EXISTS (
            SELECT 1 FROM traveler_identities o WHERE o.owner_id = traveler_identities.owner_id
              AND o.display_name = traveler_identities.display_name
              AND o.id <> traveler_identities.id)""")
    _names_index(None)
    op.drop_index(INDEX, table_name="traveler_identities")
    op.drop_column("traveler_identities", "household_id")
