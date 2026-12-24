"""Run·dere — a file that isn't removed before a day (SPEC-13 §7.4, D-196).

`documents.kept_until`: the earliest day the retention job may remove a file. An
imported archive sets it, so a file whose trip ended long ago isn't gone the same
night. Empty for every file there is: the rule alone decides, as before.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have it).

Revision ID: 0073
Revises: 0072
"""
import sqlalchemy as sa
from alembic import op

revision = "0073"
down_revision = "0072"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("documents")}
    if "kept_until" not in cols:
        op.add_column("documents", sa.Column("kept_until", sa.Date))


def downgrade() -> None:
    op.drop_column("documents", "kept_until")
