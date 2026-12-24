"""Run·dere — trips on other servers that people here joined (SPEC-14 §6.1, D-272).

- `linked_trips`: one row per trip a person joined. Its credential is encrypted.
- `traveler_identities.link_id`: a person who is only here because a linked trip
  names them. Names stay unique among a person's own people (D-265) and may repeat
  among these, so the unique index leaves them out, as it does a household's (0068).

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0072
Revises: 0068
"""
import sqlalchemy as sa
from alembic import op

revision = "0072"
down_revision = "0068"
branch_labels = None
depends_on = None

TABLE, PEOPLE = "linked_trips", "traveler_identities"
NAMES = "uq_traveler_identities_owner_name"


def _names_index(where: str) -> None:
    only = sa.text(where)
    op.drop_index(NAMES, table_name=PEOPLE, if_exists=True)
    op.create_index(NAMES, PEOPLE, ["owner_id", "display_name"], unique=True,
                    sqlite_where=only, postgresql_where=only)


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), nullable=False),
            sa.Column("trip_id", sa.String(36)),
            sa.Column("host_url", sa.String(300), nullable=False),
            sa.Column("host_server_id", sa.String(36)),
            sa.Column("seen_server_id", sa.String(36)),
            sa.Column("role", sa.String(16)),
            sa.Column("name", sa.String(200)),
            sa.Column("credential_ct", sa.Text()),
            sa.Column("invite_hash", sa.String(64)),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("last_error", sa.String(32)),
            sa.Column("failures", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("etag", sa.String(128)),
            sa.Column("refreshed_at", sa.DateTime(timezone=True)),
            sa.Column("tried_at", sa.DateTime(timezone=True)),
            sa.Column("next_at", sa.DateTime(timezone=True)),
            sa.Column("claim", sa.String(32)),
            sa.Column("claim_until", sa.DateTime(timezone=True)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "invite_hash", name="uq_linked_trip_invite"),
        )
        op.create_index(f"ix_{TABLE}_user_id", TABLE, ["user_id"])
        op.create_index(f"ix_{TABLE}_trip_id", TABLE, ["trip_id"], unique=True)
        op.create_index(f"ix_{TABLE}_next_at", TABLE, ["next_at"])
    if "link_id" not in {c["name"] for c in insp.get_columns(PEOPLE)}:
        op.add_column(PEOPLE, sa.Column("link_id", sa.String(36)))
    op.create_index(f"ix_{PEOPLE}_link_id", PEOPLE, ["link_id"], if_not_exists=True)
    _names_index("link_id IS NULL AND household_id IS NULL")


def downgrade() -> None:
    # What only a link explains goes with it: a copy nobody can refresh would look
    # like a trip of the person's own.
    copies = "(SELECT id FROM trips WHERE source = 'linked')"
    op.execute("DELETE FROM trip_activity_travelers WHERE activity_id IN "
               f"(SELECT id FROM trip_activities WHERE trip_id IN {copies})")
    op.execute(f"DELETE FROM trip_activities WHERE trip_id IN {copies}")
    op.execute(f"DELETE FROM trip_travelers WHERE trip_id IN {copies}")
    op.execute(f"UPDATE journal_entries SET trip_id = NULL WHERE trip_id IN {copies}")
    op.execute("DELETE FROM trips WHERE source = 'linked'")
    op.execute("DELETE FROM origins WHERE via = 'link'")
    op.execute(f"DELETE FROM {PEOPLE} WHERE link_id IS NOT NULL")
    _names_index("household_id IS NULL")               # as 0068 left it
    op.drop_index(f"ix_{PEOPLE}_link_id", table_name=PEOPLE)
    op.drop_column(PEOPLE, "link_id")
    op.drop_table(TABLE)
