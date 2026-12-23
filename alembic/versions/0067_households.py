"""Run·dere — households (SPEC-16, D-280).

`households`, `household_members` (one account, one household: the account is
the primary key) and `household_invites`.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have these).

Revision ID: 0067
Revises: 0066
"""
import sqlalchemy as sa
from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def _when(name: str, **kw):
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def upgrade() -> None:
    have = set(sa.inspect(op.get_bind()).get_table_names())
    if "households" not in have:
        op.create_table(
            "households",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("name", sa.String(80), nullable=False),
            _when("created_at", nullable=False),
        )
    if "household_members" not in have:
        op.create_table(
            "household_members",
            sa.Column("user_id", sa.String(36), primary_key=True),
            sa.Column("household_id", sa.String(36), nullable=False),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("managed", sa.Boolean, nullable=False, server_default="0"),
            _when("joined_at", nullable=False),
        )
        op.create_index("ix_household_members_household_id", "household_members",
                        ["household_id"])
    if "household_invites" not in have:
        op.create_table(
            "household_invites",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("household_id", sa.String(36), nullable=False),
            sa.Column("created_by", sa.String(36), nullable=False),
            sa.Column("user_id", sa.String(36)),
            sa.Column("typed", sa.String(255)),
            sa.Column("code_hash", sa.String(64), unique=True),
            sa.Column("answer", sa.String(16)),
            _when("cancelled_at"),
            _when("created_at", nullable=False),
            _when("expires_at", nullable=False),
            sa.UniqueConstraint("household_id", "typed", "created_by",
                                name="uq_household_invite"),
        )
        for col in ("household_id", "created_by", "user_id", "expires_at"):
            op.create_index(f"ix_household_invites_{col}", "household_invites", [col])


def downgrade() -> None:
    for table in ("household_invites", "household_members", "households"):
        op.drop_table(table)
