"""Run·dere — what a person entered stays theirs when their login is unlinked (D-294).

`traveler_identities.details_user_id`, `homes_user_id`, `packing_user_id`: the
account whose own travel details, homes and packing profile these are (soft
links), as `profile_user_id` already is for the discovery profile (D-289).

- **Linked now:** all three become that account's. Where two accounts share one
  traveller they stay both of theirs, unmarked.
- **Unlinked before this:** nothing recorded whose the data was, so it stays as it
  is, and whoever looks after the traveller still sees it. The one exception is a
  traveller whose discovery profile is already marked, which takes the same mark.
- **A linked traveller becomes its account's own** (D-265), as 0062 did for those
  linked then: "Name (2)" where the account already has someone by that name.

- **Homes from before 4.1 that name nobody** become the `self` traveller's (the first
  by id), whose pages have always shown them. So do the oldest packing and discovery
  profile that name nobody, where it has none of its own. Without a `self` traveller
  they stay the server's. A profile left naming nobody stays in the table, and is
  shown to no one while people sign in.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have these). Marks are filled in only when their
column is added: a second time would take what someone else saved since.

**A downgrade forgets whose it was.** (The homes keep their traveller: 5.2 reads
them the same.) What an unlinked account left is then shown
to whoever looks after the traveller, and upgrading again can't tell.

Revision ID: 0075
Revises: 0072
"""
import sqlalchemy as sa
from alembic import op

revision = "0075"
down_revision = "0072"
branch_labels = None
depends_on = None

MARKS = ("details_user_id", "homes_user_id", "packing_user_id")
people = sa.table("traveler_identities", sa.column("id", sa.Integer),
                  sa.column("display_name", sa.String), sa.column("owner_id", sa.String),
                  sa.column("profile_user_id", sa.String), sa.column("link_id", sa.String),
                  *(sa.column(c, sa.String) for c in MARKS))
# Never a name that came with a linked trip (SPEC-14 §6.1): nobody is that traveller.
ours = people.c.link_id.is_(None)
users = sa.table("users", sa.column("id", sa.String), sa.column("traveler_id", sa.Integer))


def _cols() -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns("traveler_identities")}


def upgrade() -> None:
    have = _cols()
    added = [c for c in MARKS if c not in have]
    for name in added:
        op.add_column("traveler_identities", sa.Column(name, sa.String(36)))
    if added:
        linked = sa.select(users.c.traveler_id).where(users.c.traveler_id.isnot(None))
        account = (sa.select(sa.func.min(users.c.id)).where(users.c.traveler_id == people.c.id)
                   .having(sa.func.count() == 1).scalar_subquery())
        op.execute(people.update().where(ours, people.c.id.in_(linked))
                   .values(dict.fromkeys(added, account)))
        op.execute(people.update().where(ours, people.c.id.notin_(linked))
                   .values(dict.fromkeys(added, people.c.profile_user_id)))
    _name_the_unnamed()
    _own_themselves()


def _name_the_unnamed() -> None:
    bind = op.get_bind()
    me = bind.execute(sa.text(
        "SELECT min(id) FROM traveler_identities WHERE kind = 'self' AND link_id IS NULL")).scalar()
    if me is None:
        return
    bind.execute(sa.text("UPDATE home_profiles SET traveler_id = :me "
                         "WHERE traveler_id IS NULL"), {"me": me})
    for table in ("packing_profiles", "discovery_profiles"):
        if not bind.execute(sa.text(f"SELECT count(*) FROM {table} WHERE traveler_id = :me"),
                            {"me": me}).scalar():
            first = bind.execute(sa.text(f"SELECT id FROM {table} WHERE traveler_id IS NULL "
                                         "ORDER BY created_at, id LIMIT 1")).scalar()
            if first is not None:
                bind.execute(sa.text(f"UPDATE {table} SET traveler_id = :me WHERE id = :id"),
                             {"me": me, "id": first})


def _own_themselves() -> None:
    bind = op.get_bind()
    sole = (sa.select(users.c.traveler_id, sa.func.min(users.c.id).label("account"))
            .where(users.c.traveler_id.isnot(None))
            .group_by(users.c.traveler_id).having(sa.func.count() == 1).subquery())
    rows = bind.execute(
        sa.select(people.c.id, people.c.display_name, sole.c.account)
        .join(sole, sole.c.traveler_id == people.c.id)
        .where(ours, sa.or_(people.c.owner_id.is_(None), people.c.owner_id != sole.c.account))
        .order_by(people.c.id)).all()
    for tid, base, account in rows:
        taken = {n for (n,) in bind.execute(sa.select(people.c.display_name).where(
            ours, people.c.owner_id == account, people.c.id != tid))}
        name, n = base, 2
        while name in taken:
            name, n = f"{base[:120]} ({n})", n + 1
        bind.execute(people.update().where(people.c.id == tid)
                     .values(display_name=name, owner_id=account))


def downgrade() -> None:
    for name in MARKS:
        op.drop_column("traveler_identities", name)
