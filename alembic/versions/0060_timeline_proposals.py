"""Run·dere — firm and proposed times on the timeline (D-252, D-253; YONDER-406).

- `trip_activities.proposed_start`, `proposed_end` (ISO local
  "YYYY-MM-DDTHH:MM"), `proposed_by` (user id; NULL = seeded by the server) and
  `proposed_at`: a tentative time beside the firm one (SPEC-8 §16.1).
- `users.day_start_time` ("HH:MM", NULL = 08:00): where a drop onto an empty
  day lands (§16.3).
- Every existing date-only lodging item gets its tentative 3 PM check-in and
  11 AM check-out as a proposal, once (§16.1). Undated items need no rows: an
  item without a firm date is an unscheduled proposal by derivation (amends
  D-210).

Revision ID: 0060
Revises: 0059
"""
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None

_ACTS = sa.table(
    "trip_activities",
    sa.column("id", sa.String), sa.column("type", sa.String),
    sa.column("starts_at", sa.String), sa.column("values", sa.JSON),
    sa.column("proposed_start", sa.String), sa.column("proposed_end", sa.String),
    sa.column("proposed_at", sa.DateTime(timezone=True)),
)


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _seed_hotels(bind) -> None:
    # Kept in step with app/trips/proposals.py seed_hotel_times; a migration
    # doesn't import app code, so a later change there can't rewrite history.
    now = datetime.now(timezone.utc)
    rows = bind.execute(sa.select(_ACTS.c.id, _ACTS.c.starts_at, _ACTS.c["values"])
                        .where(_ACTS.c.type == "lodging",
                               _ACTS.c.proposed_start.is_(None))).all()
    for rid, starts_at, values in rows:
        values = values or {}
        start = values.get("when") or starts_at or ""
        if len(start) != 10:
            continue
        end = values.get("endWhen") or ""
        bind.execute(_ACTS.update().where(_ACTS.c.id == rid).values(
            proposed_start=f"{start}T15:00",
            proposed_end=f"{end}T11:00" if len(end) == 10 else None,
            proposed_at=now))


def upgrade() -> None:
    acts = _cols("trip_activities")
    for name, col in (("proposed_start", sa.String(16)), ("proposed_end", sa.String(16)),
                      ("proposed_by", sa.String(36)),
                      ("proposed_at", sa.DateTime(timezone=True))):
        if name not in acts:
            op.add_column("trip_activities", sa.Column(name, col))
    if "day_start_time" not in _cols("users"):
        op.add_column("users", sa.Column("day_start_time", sa.String(5)))
    _seed_hotels(op.get_bind())


def downgrade() -> None:
    op.drop_column("users", "day_start_time")
    for name in ("proposed_at", "proposed_by", "proposed_end", "proposed_start"):
        op.drop_column("trip_activities", name)
