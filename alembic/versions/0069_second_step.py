"""Run·dere — a second step at sign-in (SPEC-17, D-287; YONDER-470).

- `user_mfa` and `mfa_recovery_codes`: a person's authenticator key (encrypted)
  and their recovery codes (hashed).
- `mfa` on refresh tokens, authorization codes, grants and personal API tokens:
  whether a second step was passed when they began. False for every existing
  row. Nothing requires one until an admin turns it on, so an upgrade signs
  nobody out.
- `personal_api_tokens.mfa_waived`: tokens an admin chose to keep.
- `users.password_kept` (§5). No account's password is turned off here: that
  happens at its next SSO sign-in.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have all of this).

Revision ID: 0069
Revises: 0067
"""
import sqlalchemy as sa
from alembic import op

revision = "0069"
down_revision = "0067"
branch_labels = None
depends_on = None

FLAGS = (("refresh_tokens", "mfa"), ("oauth_codes", "mfa"), ("oauth_grants", "mfa"),
         ("personal_api_tokens", "mfa"), ("personal_api_tokens", "mfa_waived"),
         ("users", "password_kept"))


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for table, column in FLAGS:
        if column not in {c["name"] for c in insp.get_columns(table)}:
            op.add_column(table, sa.Column(column, sa.Boolean(), nullable=False,
                                           server_default=sa.false()))
    if not insp.has_table("user_mfa"):
        op.create_table(
            "user_mfa",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), nullable=False),
            sa.Column("secret_enc", sa.Text()),
            sa.Column("pending_enc", sa.Text()),
            sa.Column("confirmed_at", sa.DateTime(timezone=True)),
            sa.Column("last_step", sa.Integer()),
            sa.Column("link_hash", sa.String(64)),
            sa.Column("link_expires_at", sa.DateTime(timezone=True)),
        )
        op.create_index("ix_user_mfa_user_id", "user_mfa", ["user_id"], unique=True)
        op.create_index("ix_user_mfa_link_hash", "user_mfa", ["link_hash"])
    if not insp.has_table("mfa_recovery_codes"):
        op.create_table(
            "mfa_recovery_codes",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.String(36), nullable=False),
            sa.Column("code_hash", sa.String(64), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True)),
            sa.UniqueConstraint("user_id", "code_hash", name="uq_mfa_recovery_code"),
        )
        op.create_index("ix_mfa_recovery_codes_user_id", "mfa_recovery_codes", ["user_id"])


def downgrade() -> None:
    op.drop_table("mfa_recovery_codes")
    op.drop_table("user_mfa")
    for table, column in FLAGS:
        with op.batch_alter_table(table) as batch:
            batch.drop_column(column)
