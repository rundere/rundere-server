"""Run·dere — a second step at sign-in (SPEC-17, D-287; YONDER-470).

- `user_mfa` and `mfa_recovery_codes`: a person's authenticator key (encrypted)
  and their recovery codes (hashed).
- `mfa` on refresh tokens, authorization codes, grants and personal API tokens:
  whether a second step was passed when they began. False for every existing
  row. Nothing requires one until an admin turns it on, so an upgrade signs
  nobody out.
- `personal_api_tokens.mfa_waived`: tokens an admin chose to keep.
- `users.email_unproven_at` and `user_mfa.proven`/`link_proven` (§3.1): what a
  password alone may have set up. `enrolment_id` and the counts of wrong codes (§4).
  Nothing is known about earlier changes.
- `trip_links.made_with` (§3.2): NULL, so made with only a password, for every
  link there is.
- `household_members.manager_by`/`made_with` (§3.2): the same for managers, with
  who made them read from the account log. `users.access_review`.
- `users.password_chosen_by` (§4.2): "earlier" for every password whose owner
  the records can't show chose it. That limits what admins can do to the
  account; it changes nothing about signing in.
- `users.password_kept` (§5). No account's password is turned off here: that
  happens at its next SSO sign-in.

Safe to run again, and on a fresh database (the baseline is built from the
current models, which already have all of this).

Revision ID: 0069
Revises: 0068
"""
import sqlalchemy as sa
from alembic import op

revision = "0069"
down_revision = "0068"
branch_labels = None
depends_on = None

FLAGS = (("refresh_tokens", "mfa"), ("oauth_codes", "mfa"), ("oauth_grants", "mfa"),
         ("personal_api_tokens", "mfa"), ("personal_api_tokens", "mfa_waived"),
         ("users", "password_kept"))


def _who_chose_the_passwords(bind) -> None:
    """Mark the passwords an admin may know. Two things show that the owner chose
    it: a reset link used since anyone else last set it, or being the admin who
    set the server up. Sign-ups and own changes were never written down, so
    they are marked too; the next own change or reset clears it."""
    meta = sa.MetaData()
    users = sa.Table("users", meta, autoload_with=bind)
    resets = sa.Table("password_reset_tokens", meta, autoload_with=bind)
    events = sa.Table("account_events", meta, autoload_with=bind)
    own, other = {}, {}
    for uid, at in bind.execute(sa.select(resets.c.user_id, resets.c.used_at)
                                .where(resets.c.used_at.isnot(None))):
        own[uid] = max(at, own.get(uid, at))
    for uid, actor, at in bind.execute(
            sa.select(events.c.user_id, events.c.actor_id, events.c.at)
            .where(events.c.action == "password_set", events.c.user_id.isnot(None))):
        by = own if actor == uid else other
        by[uid] = max(at, by.get(uid, at))
    first = bind.execute(sa.select(users.c.id, users.c.is_admin)
                         .order_by(users.c.created_at).limit(1)).first()
    if first is not None and first.is_admin and first.id not in other:
        own.setdefault(first.id, None)
    for (uid,) in bind.execute(sa.select(users.c.id).where(
            users.c.password_hash.isnot(None))).all():
        if uid in own and (uid not in other or own[uid] > other[uid]):
            continue
        bind.execute(users.update().where(users.c.id == uid).values(password_chosen_by="earlier"))


def _who_made_the_managers(bind) -> None:
    """From the account log: who started a household made themself its manager.
    Unknown stays empty, which counts as a password alone."""
    meta = sa.MetaData()
    members = sa.Table("household_members", meta, autoload_with=bind)
    events = sa.Table("account_events", meta, autoload_with=bind)
    for (uid,) in bind.execute(sa.select(members.c.user_id)
                               .where(members.c.role == "manager",
                                      members.c.manager_by.is_(None))).all():
        last = bind.execute(sa.select(events.c.actor_id, events.c.action).where(
            events.c.user_id == uid,
            events.c.action.in_(("household_created", "household_manager_on")))
            .order_by(events.c.at.desc()).limit(1)).first()
        if last is None:
            continue
        # No actor: the server, when the last manager's account was deleted.
        by = uid if last.action == "household_created" or last.actor_id is None else last.actor_id
        bind.execute(members.update().where(members.c.user_id == uid).values(manager_by=by))


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    columns = {c["name"] for c in insp.get_columns("users")}
    if "email_unproven_at" not in columns:
        op.add_column("users", sa.Column("email_unproven_at", sa.DateTime(timezone=True)))
    if "password_chosen_by" not in columns:          # once: later runs know better
        op.add_column("users", sa.Column("password_chosen_by", sa.String(8)))
        _who_chose_the_passwords(op.get_bind())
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
            sa.Column("proven", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("link_proven", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("enrolment_id", sa.String(16)),
            sa.Column("wrong", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("wrong_since", sa.DateTime(timezone=True)),
            sa.Column("known_wrong", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("known_since", sa.DateTime(timezone=True)),
            sa.Column("given_back_at", sa.DateTime(timezone=True)),
            sa.Column("given_back_before", sa.DateTime(timezone=True)),
            sa.Column("reviewed_at", sa.DateTime(timezone=True)),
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
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("user_mfa")}
    for name, kind, default in (                     # a database from an earlier build of this
            ("proven", sa.Boolean(), sa.false()), ("link_proven", sa.Boolean(), sa.false()),
            ("enrolment_id", sa.String(16), None),
            ("wrong", sa.Integer(), "0"), ("wrong_since", sa.DateTime(timezone=True), None),
            ("known_wrong", sa.Integer(), "0"), ("known_since", sa.DateTime(timezone=True), None),
            ("given_back_at", sa.DateTime(timezone=True), None),
            ("given_back_before", sa.DateTime(timezone=True), None),
            ("reviewed_at", sa.DateTime(timezone=True), None)):
        if name not in have:
            op.add_column("user_mfa", sa.Column(name, kind, nullable=default is None,
                                                server_default=default))
    if "made_with" not in {c["name"] for c in insp.get_columns("trip_links")}:
        op.add_column("trip_links", sa.Column("made_with", sa.String(8)))
    if "access_review" not in columns:
        op.add_column("users", sa.Column("access_review", sa.String(8)))
    if "manager_by" not in {c["name"] for c in insp.get_columns("household_members")}:
        op.add_column("household_members", sa.Column("manager_by", sa.String(36)))
        op.add_column("household_members", sa.Column("made_with", sa.String(8)))
    _who_made_the_managers(op.get_bind())


def downgrade() -> None:
    with op.batch_alter_table("household_members") as batch:
        batch.drop_column("made_with")
        batch.drop_column("manager_by")
    with op.batch_alter_table("trip_links") as batch:
        batch.drop_column("made_with")
    op.drop_table("mfa_recovery_codes")
    op.drop_table("user_mfa")
    for table, column in FLAGS:
        with op.batch_alter_table(table) as batch:
            batch.drop_column(column)
    with op.batch_alter_table("users") as batch:
        batch.drop_column("access_review")
        batch.drop_column("password_chosen_by")
        batch.drop_column("email_unproven_at")
