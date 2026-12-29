"""Run·dere — accounts a household's managers look after (SPEC-16 §4.1, D-286, D-299).

On `household_members`, whose `managed` has been there since 0067 and was never set:

- `managed_by`/`managed_with`/`managed_at`: who made the account, how sure that is
  (as `made_with`, SPEC-17 §3.2) and when.
- `link_hash`/`link_by`/`link_with`/`link_at`/`link_expires_at`: the sign-in link
  that waits to be used, if there is one.
- `entered_by`/`entered_with`/`entered_at`: the last one that was used.
- `turned_off`: a manager turned the account off, so a manager can turn it on.

No existing account is managed, so nothing is filled in. Safe to run again, and on a
fresh database (the baseline is built from the current models, which have all this).

Revision ID: 0078
Revises: 0069
"""
import sqlalchemy as sa
from alembic import op

revision = "0078"
down_revision = "0069"
branch_labels = None
depends_on = None

TABLE, INDEX = "household_members", "ix_household_members_link_hash"
_AT = sa.DateTime(timezone=True)
COLUMNS = (("managed_by", sa.String(36)), ("managed_with", sa.String(8)), ("managed_at", _AT),
           ("link_hash", sa.String(64)), ("link_by", sa.String(36)), ("link_with", sa.String(8)),
           ("link_at", _AT), ("link_expires_at", _AT),
           ("entered_by", sa.String(36)), ("entered_with", sa.String(8)), ("entered_at", _AT))


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns(TABLE)}
    for name, kind in COLUMNS:
        if name not in have:
            op.add_column(TABLE, sa.Column(name, kind))
    if "turned_off" not in have:
        op.add_column(TABLE, sa.Column("turned_off", sa.Boolean(), nullable=False,
                                       server_default=sa.false()))
    if INDEX not in {i["name"] for i in insp.get_indexes(TABLE)}:
        op.create_index(INDEX, TABLE, ["link_hash"], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("turned_off")
        for name, _ in reversed(COLUMNS):
            batch.drop_column(name)
