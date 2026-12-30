"""Run·dere — accounts a household's managers look after (SPEC-16 §4.1, D-286, D-299).

- `account_marks`: for each account a manager made, who made it, who made the sign-in link
  it was last opened with, and who released it, how sure each is (SPEC-17 §3.2) and when;
  the link that waits to be used; an address a manager typed. Of the account and not of its
  membership, so that nothing done to that washes it out.
- `household_members.turned_off`: a manager turned the account off, so a manager can turn
  it on. (`managed` has been there since 0067 and was never set.)

No existing account is managed, so nothing is filled in. Safe to run again, and on a
fresh database (the baseline is built from the current models, which have all this).

Revision ID: 0078
Revises: 0080
"""
import sqlalchemy as sa
from alembic import op

revision = "0078"
down_revision = "0080"
branch_labels = None
depends_on = None

_AT = sa.DateTime(timezone=True)


def _four(what: str) -> list:
    return [sa.Column(f"{what}_by", sa.String(36)), sa.Column(f"{what}_under", sa.String(36)),
            sa.Column(f"{what}_with", sa.String(8)), sa.Column(f"{what}_at", _AT)]


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "turned_off" not in {c["name"] for c in insp.get_columns("household_members")}:
        op.add_column("household_members", sa.Column(
            "turned_off", sa.Boolean(), nullable=False, server_default=sa.false()))
    if not insp.has_table("account_marks"):
        op.create_table(
            "account_marks",
            sa.Column("user_id", sa.String(36), primary_key=True),
            *_four("made"), *_four("entered"), *_four("released"),
            sa.Column("link_hash", sa.String(64)),
            sa.Column("link_by", sa.String(36)),
            sa.Column("link_with", sa.String(8)),
            sa.Column("link_at", _AT),
            sa.Column("link_expires_at", _AT),
            sa.Column("typed_email", sa.String(255)),
            sa.Column("removed", sa.String(255)),
            sa.Column("sso_ok", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
        op.create_index("ix_account_marks_link_hash", "account_marks", ["link_hash"], unique=True)


def downgrade() -> None:
    op.drop_table("account_marks")
    with op.batch_alter_table("household_members") as batch:
        batch.drop_column("turned_off")
