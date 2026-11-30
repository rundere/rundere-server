"""Run·dere — how often Surprise me moves on (D-257, YONDER-416).

- `users.theme_every`: `day` (the default) or `week`. Used only while the
  person's `ui_theme` is `random`.

The server's default theme for new accounts (D-258) is a `server_settings` row
(`appearance.default_theme`), so it needs no column.

SPEC-8 §16 planned 0058 for proposed times (YONDER-406); they now take 0060.

Revision ID: 0058
Revises: 0057
"""
import sqlalchemy as sa
from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("users")}
    if "theme_every" not in cols:
        op.add_column("users", sa.Column("theme_every", sa.String(8), nullable=False,
                                         server_default="day"))


def downgrade() -> None:
    op.drop_column("users", "theme_every")
