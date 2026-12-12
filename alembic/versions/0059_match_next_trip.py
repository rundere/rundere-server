"""Run·dere — Match my next trip (D-259, YONDER-417).

- `trips.theme`: the trip's own theme, an editor's override. NULL = use the
  proposal.
- `trips.theme_suggestion`, `trips.theme_suggestion_key`: the theme the local
  model proposed from the trip's destinations and months, and a fingerprint of
  what it was made from, so a change makes a new proposal.
- `users.theme_fallback`: the person's own theme (an id or "random") when no
  trip decides. NULL = the server's default (D-258).

Revision ID: 0059
Revises: 0058
"""
import sqlalchemy as sa
from alembic import op

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    trips = _cols("trips")
    for name, width in (("theme", 32), ("theme_suggestion", 32), ("theme_suggestion_key", 40)):
        if name not in trips:
            op.add_column("trips", sa.Column(name, sa.String(width)))
    if "theme_fallback" not in _cols("users"):
        op.add_column("users", sa.Column("theme_fallback", sa.String(32)))


def downgrade() -> None:
    op.drop_column("users", "theme_fallback")
    for name in ("theme_suggestion_key", "theme_suggestion", "theme"):
        op.drop_column("trips", name)
