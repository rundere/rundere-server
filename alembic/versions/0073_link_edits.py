"""Run·dere — a traveller changes a trip through its host (SPEC-14 §9).

- `trip_link_edits` (host): which link changed what and when, so that a request sent
  twice counts once and the owner sees who it was.
- `linked_trips.editing`, `.you` (guest): whether the host takes changes, and what it
  calls the person.
- `origins.version` (guest): the state of an item that a change to it names.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have this).

Revision ID: 0073
Revises: 0072
"""
import sqlalchemy as sa
from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None

TABLE = "trip_link_edits"
COLUMNS = (("linked_trips", "editing", sa.Boolean(), {"nullable": False, "server_default": "0"}),
           ("linked_trips", "you", sa.String(32), {}),
           ("origins", "version", sa.String(32), {}))


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("link_id", sa.String(36), nullable=False),
            sa.Column("request_id", sa.String(64), nullable=False),
            sa.Column("body_hash", sa.String(64), nullable=False),
            sa.Column("trip_id", sa.String(36), nullable=False),
            sa.Column("activity_id", sa.String(36), nullable=False),
            sa.Column("traveler_id", sa.Integer(), nullable=False),
            sa.Column("action", sa.String(16), nullable=False),
            sa.Column("at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("link_id", "request_id", name="uq_trip_link_edit"),
        )
        op.create_index(f"ix_{TABLE}_trip_id", TABLE, ["trip_id"])
    for table, name, kind, more in COLUMNS:
        if name not in {c["name"] for c in insp.get_columns(table)}:
            op.add_column(table, sa.Column(name, kind, **more))
    # A copy made before this asks for the whole trip again, versions included.
    op.execute("UPDATE linked_trips SET etag = NULL")


def downgrade() -> None:
    for table, name, _, _ in reversed(COLUMNS):
        op.drop_column(table, name)
    op.drop_table(TABLE)
