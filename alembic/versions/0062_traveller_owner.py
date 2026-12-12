"""Run·dere — travellers belong to someone (D-265; YONDER-428).

- `traveler_identities.owner_id`: the user a traveller belongs to (soft link).
  Backfilled once:
  - a traveller linked to an account is owned by that account;
  - otherwise, by the owner of the earliest trip whose roster lists them;
  - a guest on no trip keeps NULL, which admins only see (house rule 2).
- `display_name` is no longer unique across the server, only per owner
  (`uq_traveler_identities_owner_name`), so two people can each have a guest
  called "Mum".

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have all of this).

Revision ID: 0062
Revises: 0061
"""
import sqlalchemy as sa
from alembic import op

revision = "0062"
down_revision = "0061"
branch_labels = None
depends_on = None

TABLE = "traveler_identities"
_PAIR = "uq_traveler_identities_owner_name"
_OWNER_IX = "ix_traveler_identities_owner_id"
_PG_NAME_UNIQUE = "traveler_identities_display_name_key"


def _insp():
    return sa.inspect(op.get_bind())


def _name_is_unique() -> bool:
    insp = _insp()
    uniques = [u["column_names"] for u in insp.get_unique_constraints(TABLE)]
    uniques += [ix["column_names"] for ix in insp.get_indexes(TABLE) if ix.get("unique")]
    return ["display_name"] in uniques


def upgrade() -> None:
    bind = op.get_bind()
    if "owner_id" not in {c["name"] for c in _insp().get_columns(TABLE)}:
        op.add_column(TABLE, sa.Column("owner_id", sa.String(36)))
    if _OWNER_IX not in {ix["name"] for ix in _insp().get_indexes(TABLE)}:
        op.create_index(_OWNER_IX, TABLE, ["owner_id"])

    if _name_is_unique():
        if bind.dialect.name == "postgresql":
            op.execute(f"ALTER TABLE {TABLE} DROP CONSTRAINT IF EXISTS {_PG_NAME_UNIQUE}")
        else:
            # SQLite can't drop a constraint in place, and 0004's is unnamed:
            # name it for the batch rebuild, then drop it.
            with op.batch_alter_table(TABLE, naming_convention={
                    "uq": "uq_%(table_name)s_%(column_0_name)s"}) as batch:
                batch.drop_constraint("uq_traveler_identities_display_name", type_="unique")

    # The backfill (D-265). Each step only fills rows still without an owner.
    op.execute(f"""
        UPDATE {TABLE} SET owner_id = (
            SELECT u.id FROM users u WHERE u.traveler_id = {TABLE}.id
            ORDER BY u.created_at, u.id LIMIT 1)
        WHERE owner_id IS NULL
          AND EXISTS (SELECT 1 FROM users u WHERE u.traveler_id = {TABLE}.id)""")
    op.execute(f"""
        UPDATE {TABLE} SET owner_id = (
            SELECT t.owner_id FROM trip_travelers tt JOIN trips t ON t.id = tt.trip_id
            WHERE tt.traveler_id = {TABLE}.id AND t.owner_id IS NOT NULL
            ORDER BY t.created_at, t.id LIMIT 1)
        WHERE owner_id IS NULL""")

    if _PAIR not in {ix["name"] for ix in _insp().get_indexes(TABLE)}:
        op.create_index(_PAIR, TABLE, ["owner_id", "display_name"], unique=True)


def downgrade() -> None:
    op.drop_index(_PAIR, table_name=TABLE)
    op.drop_index(_OWNER_IX, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("owner_id")
