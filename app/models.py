"""Phase 0 data model (HANDOFF Task 5, amended by D-24/D-25):
travel_items, item_keys (A5), ingest_batches, commit_attempts, source_rules,
api_keys, artifacts, home_profiles, rule_settings.
`collection_hints` is deliberately ABSENT — cut from MVP (D-24).

JSON columns become JSONB on Postgres, plain JSON on SQLite (tests).
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

from sqlalchemy import (Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, JSON,
                        String, Text, UniqueConstraint, false, text)
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

JsonCol = JSON().with_variant(JSONB(), "postgresql")


def _uuid() -> str:
    return str(uuid.uuid4())


def _running_version() -> str:
    from app.config import settings
    return settings.app_version


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _default_theme(context) -> str:
    """D-258: a new account starts with the server's default theme, whichever
    way it is made (sign-up, SSO, proxy, an admin). Read in the insert's own
    transaction; Base when unset, unknown or unreadable."""
    from sqlalchemy import text

    from app import themes
    try:
        value = context.connection.execute(
            text("SELECT value FROM server_settings WHERE key = :k"),
            {"k": themes.DEFAULT_KEY}).scalar()
    except Exception:  # noqa: BLE001 - never block making an account
        return themes.BASE
    return value if themes.is_choice(value) else themes.BASE


def _slug(text: str | None) -> str:
    """A stable snake_case key from a label — "Car Phone Mount" -> "car_phone_mount"
    — matching the seed catalog's id convention. Falls back to a uuid fragment when
    the text has no usable characters."""
    import re
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return s[:64] or ("item_" + _uuid()[:8])


def _slug_from_label(ctx) -> str:
    """Column default: derive `id` from the row's `label` on insert (used by
    PackingCatalogItem, whose PK is a slug the owner shouldn't have to type)."""
    return _slug(ctx.get_current_parameters().get("label"))


def _phrase_id(ctx) -> str:
    """PhrasebookPhrase PK on insert: `{lang}:{key}` (one phrase per lang+key)."""
    p = ctx.get_current_parameters()
    return f"{(p.get('lang_code') or '').strip().lower()}:{(p.get('phrase_key') or '').strip()}"


def _region_lang_id(ctx) -> str:
    """RegionalLanguage PK on insert: `{country}:{region}:{lang}`."""
    p = ctx.get_current_parameters()
    return (f"{(p.get('country') or '').strip().upper()}:"
            f"{(p.get('region') or '').strip().lower()}:"
            f"{(p.get('lang_code') or '').strip().lower()}")


class Base(DeclarativeBase):
    pass


class TravelItem(Base):
    """The one state table (HANDOFF pipeline). The envelope sub-objects stay
    JSON: the canonical schema is the contract, jsonschema+rules.py the gate —
    mirroring them as columns would create a second, drifting schema."""
    __tablename__ = "travel_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    batch_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("ingest_batches.id"), index=True)
    # A5 identity; null until resolution. NOT unique: several rows legitimately
    # share one key over time — a recapture (no_change), an update, a
    # cancellation superseding its confirmation — chained via
    # revision.prior_item_id (D-13) and kept forever (D-15). Identity
    # lives in item_keys, which maps a key to one item per owner (D-270).
    canonical_key: Mapped[str | None] = mapped_column(String(512), index=True)
    item_type: Mapped[str | None] = mapped_column(String(32), index=True)
    segment_index: Mapped[int | None] = mapped_column(Integer)
    segment_count: Mapped[int | None] = mapped_column(Integer)
    booking_group_id: Mapped[str | None] = mapped_column(String(64), index=True)
    schema_version: Mapped[str | None] = mapped_column(String(16))
    artifact_sha256: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("artifacts.sha256"))
    # Yonder 2.1.2: soft link to an in-house Yonder Trip, set by the review trip
    # picker. Independent of the AdventureLog collection (resolution.collection_id)
    # — Yonder trips are their own trip system, not a mirror. Plain column, no DB
    # FK (see migration 0008); the trips delete route clears dangling links.
    trip_id: Mapped[str | None] = mapped_column(String(36), index=True)
    # 4.0 Phase 2 (D-120): the submitting user, inherited from the ingest batch
    # (key.user_id) or set from the /capture/web proxy user. NULL = open/legacy;
    # the review queue is scoped to owner_id (own + open). See app/scope.py.
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    status: Mapped[dict | None] = mapped_column(JsonCol)
    source: Mapped[dict | None] = mapped_column(JsonCol)
    extraction: Mapped[dict | None] = mapped_column(JsonCol)
    resolution: Mapped[dict | None] = mapped_column(JsonCol)
    revision: Mapped[dict | None] = mapped_column(JsonCol)
    review: Mapped[dict | None] = mapped_column(JsonCol)
    commit: Mapped[dict | None] = mapped_column("commit_data", JsonCol)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class ItemKey(Base):
    """A5 key set: primary + alternates. Matching = lookup on incoming keys,
    within one owner's captures (D-270). The same key may therefore sit on
    several people's items; per owner, the resolver keeps it on one."""
    __tablename__ = "item_keys"
    __table_args__ = (Index("uq_item_keys_item_key", "item_id", "key", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("travel_items.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(512), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="alternate")  # primary|alternate


class IngestBatch(Base):
    """Raw accepted /ingest payloads. 202 means 'stored', never 'processed' —
    processing happens async so an AdventureLog failure can never force
    re-parsing an email (HANDOFF pipeline invariant)."""
    __tablename__ = "ingest_batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    api_key_id: Mapped[str] = mapped_column(String(36), ForeignKey("api_keys.id"))
    # 4.0 Phase 2 (D-120): the submitting user, copied from the ingesting key's
    # user_id (or the /capture/web proxy user). Propagated onto each TravelItem's
    # owner_id. NULL = an unscoped/legacy key → open capture.
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    declared_segment_count: Mapped[int | None] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JsonCol)
    artifact_sha256: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("artifacts.sha256"))
    status: Mapped[str] = mapped_column(String(16), default="received", index=True)


class CommitAttempt(Base):
    """Verbatim HTTP exchange per write attempt (D-19). Meaning often lives
    only in the raw response body."""
    __tablename__ = "commit_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    item_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("travel_items.id", ondelete="CASCADE"), index=True)
    target: Mapped[str] = mapped_column(String(64))     # airtrail.flight, adventurelog.location:YYZ ...
    operation: Mapped[str | None] = mapped_column(String(16))
    request_payload: Mapped[dict | None] = mapped_column(JsonCol)
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_headers: Mapped[dict | None] = mapped_column(JsonCol)
    response_body: Mapped[str | None] = mapped_column(Text)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SourceRule(Base):
    """Ingestion routing rules as data (D-17). NOTE: collection_hints was cut
    from MVP (D-24); source_rules stands."""
    __tablename__ = "source_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128))
    match: Mapped[dict] = mapped_column(JsonCol)        # e.g. {"label": "Travel"}
    action: Mapped[dict] = mapped_column(JsonCol)       # e.g. {"item_type_hint": "flight"}
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    position: Mapped[int] = mapped_column(Integer, default=0)


class ApiKey(Base):
    """Per-client revocable ingest keys (Karakeep model). Only the sha256 of
    the key is stored; the plaintext is shown once at creation."""
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    client_name: Mapped[str] = mapped_column(String(128), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # 4.0 Phase 2 (D-120): scope this ingest key to a user, so captures it
    # submits are owned by them (each household member runs their own Apps Script
    # with their own key). NULL = unscoped/legacy key: refused by /ingest while
    # sign-in is on (YONDER-165); with it off, captures are ownerless as before.
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class User(Base):
    """A human account (Yonder 4.0 Phase 1a, SPEC-4 D-111). Yonder had no users
    before 4.0; this is the identity all of API/MCP/web authenticate as.

    Dual-source (D-111): `auth_source` is local | oidc | proxy. Local carries a
    scrypt `password_hash`; oidc/proxy carry `external_subject` and a null hash.
    `token_version` is the revocation lever — bumping it invalidates every
    outstanding access/web/refresh token for this user ("sign out everywhere").
    `traveler_id` (D-112) links the account to the existing self/guest roster
    (TravelerIdentity) so there is no parallel identity concept. Per-user data
    isolation is a LATER phase (2); Phase 1 only establishes who you are.
    """
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255))
    password_hash: Mapped[str | None] = mapped_column(String(255))  # null for oidc/proxy
    auth_source: Mapped[str] = mapped_column(String(16), default="local")  # local|oidc|proxy
    external_subject: Mapped[str | None] = mapped_column(String(255), index=True)  # oidc sub / proxy:<name>
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    traveler_id: Mapped[int | None] = mapped_column(Integer, index=True)  # -> traveler_identities.id
    # Support access (D-211, was the 4.1 admin sharing of migration 0027). ON: the
    # person lets admins VIEW their trips and Inbox, read-only, until
    # `support_until` (NULL = until they turn it off). OFF (the default, D-220):
    # admins see only what the person invites them into, like any other user. A UI
    # policy, not encryption — the server operator can always read the database.
    share_with_admins: Mapped[bool] = mapped_column(Boolean, default=False,
                                                    server_default="0")
    support_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # D-211: a one-time notice for people whose 4.1 sharing became read-only.
    support_notice: Mapped[bool] = mapped_column(Boolean, default=False,
                                                 server_default="0")
    # Self-registered / SSO-provisioned accounts are asked at their first sign-in
    # whether to opt in; accounts an admin creates start private, unasked (D-220).
    sharing_prompt: Mapped[bool] = mapped_column(Boolean, default=False,
                                                 server_default="0")
    # SPEC-8 D-196: an admin's per-user override of TX_DOCUMENT_QUOTA_MB (NULL =
    # the deployment default).
    document_quota_mb: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # D-234: the last version whose release notes this person closed. A new account
    # starts at the running version, so it isn't shown history; NULL (accounts from
    # before 5.0) is shown 5.0.0 up to the running version (D-247, amending D-234).
    seen_version: Mapped[str | None] = mapped_column(String(32), default=_running_version)
    # D-237: the travel theme follows the account to every device (the light/dark
    # mode stays per device, D-201). A string checked against the theme manifest,
    # not an enum, so new packages need no migration (D-240). D-239: the scenery
    # floor, on by default.
    ui_theme: Mapped[str] = mapped_column(String(32), default=_default_theme,
                                          server_default="base")
    # D-257: how often Surprise me (`ui_theme = random`) moves on: day | week.
    theme_every: Mapped[str] = mapped_column(String(8), default="day", server_default="day")
    # D-259: the person's own theme (an id or "random") when Match my next trip
    # finds no trip to decide. NULL = the server's default (D-258).
    theme_fallback: Mapped[str | None] = mapped_column(String(32))
    scenery: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    # D-253: when this person's day starts ("HH:MM"): where a drop onto an empty
    # day lands on the timeline. NULL = 08:00 (app/trips/proposals.py).
    day_start_time: Mapped[str | None] = mapped_column(String(5))
    # D-242: set while the account waits to be deleted (the pending marker). The
    # account is locked from the moment it is set; the request itself is the
    # `account_deletions` row.
    deletion_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # D-250: the existing traveller this account says it is, waiting for an admin
    # to link it. Never linked by itself (D-204). Soft link, no foreign key.
    requested_traveler_id: Mapped[int | None] = mapped_column(Integer, index=True)
    link_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # SPEC-16 §6: the household that request is for. Only its managers see it, and
    # only while the person is in it; NULL = the admins' to answer. A soft link,
    # left behind when the household closes: nobody is asked any more. Asked in a
    # household with nobody to match, only `link_requested_at` is set.
    requested_household_id: Mapped[str | None] = mapped_column(String(36))
    # D-256: the trip-map kinds this person turned off (app/trips/trip_map.py
    # KINDS), the same on every trip, device and app. What's hidden, not what's
    # shown, so a kind added later starts out shown. NULL = everything shown.
    trip_map_hidden: Mapped[list | None] = mapped_column(JsonCol)
    # SPEC-17 §5 (D-287): an account that signs in with SSO stops being `local`,
    # so the password it had before no longer works. An admin (or the operator)
    # can turn passwords back on for it; this keeps the next SSO sign-in from
    # turning them off again.
    password_kept: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")

    # SPEC-17 §3.1 (D-287): when the person last changed their address from a
    # sign-in that hadn't passed a second step. A thief with only the password
    # can do that too, so for 90 days it takes an admin's word before a setup
    # link goes there. NULL = no such change known.
    # SPEC-17 §3.2: for someone whose provider vouches for the second step, whether
    # they looked through what can reach their data. NULL: not asked yet.
    access_review: Mapped[str | None] = mapped_column(String(8))    # waiting | done
    email_unproven_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Who may know the password besides its owner (D-211, SPEC-17 §4.2): NULL =
    # they chose it; "other" = someone else did, so they choose their own at the
    # next sign-in; "earlier" = from before 5.3, when nobody wrote it down.
    password_chosen_by: Mapped[str | None] = mapped_column(String(8))

    # Not columns: facts about the credential that resolved this object, set by
    # app/second_step.py `passes`, and whether this request made the account. A
    # copy loaded some other way says no to both.
    passed_second_step = False
    just_created = False
    # …and whether a household's managers look after it (D-286), from the same place.
    managed_account = False


class UserMfa(Base):
    """A person's second step at sign-in (SPEC-17, D-287): the key their
    authenticator app holds, AES-256-GCM like D-151's credentials and bound to
    this row. It counts only once `confirmed_at` is set. `pending_enc` is a key
    being set up, so a replacement leaves the old one working until a code from
    the new one has been typed. `last_step` is the last code used, so a code
    works once. `link_hash` is the one-time setup link (§4)."""
    __tablename__ = "user_mfa"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    secret_enc: Mapped[str | None] = mapped_column(Text)
    pending_enc: Mapped[str | None] = mapped_column(Text)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_step: Mapped[int | None] = mapped_column(Integer)
    link_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    link_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Does what set this up show it was the person (§3.1), or only the password?
    proven: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    link_proven: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # A new one each time a step is set up, so what was granted under an earlier
    # one (a remembered browser, a page an admin has open) ends with it.
    enrolment_id: Mapped[str | None] = mapped_column(String(16))
    # Wrong codes this month, from browsers we don't know and from known ones (§4).
    wrong: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    wrong_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    known_wrong: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    known_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The last two emailed password resets that gave tries back (§4).
    given_back_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    given_back_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When they looked through what can reach their trips (§3.2).
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MfaRecoveryCode(Base):
    """A code for a lost phone (SPEC-17 §4.1). Shown once, stored hashed, used once."""
    __tablename__ = "mfa_recovery_codes"
    __table_args__ = (UniqueConstraint("user_id", "code_hash", name="uq_mfa_recovery_code"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserIntegration(Base):
    """A user's own connection to an AirTrail or AdventureLog instance
    (SPEC-8 D-150, YONDER-192). One per user and kind. Writes from a capture use
    the capture OWNER's connection, never anyone else's or a server-wide token.

    `credential_ct` is AES-256-GCM ciphertext bound to this row (D-151,
    app/secretbox.py) and is write-only: no page, API or MCP tool returns it;
    `credential_hint` (last 4 characters) is all that's shown. `base_url` passed
    the outbound policy when saved and is re-checked at every connect (D-152).
    `remote_user_id` is who this is on the other side — the AirTrail user id a
    flight's seat is written for. `user_id` is a soft link (house rule 3);
    deleting the user deletes their connections."""
    __tablename__ = "user_integrations"
    __table_args__ = (UniqueConstraint("user_id", "kind", name="uq_user_integration_kind"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(16))                 # airtrail | adventurelog
    base_url: Mapped[str] = mapped_column(String(512))
    public_url: Mapped[str | None] = mapped_column(String(512))   # browser links (AdventureLog)
    credential_ct: Mapped[str | None] = mapped_column(Text)
    credential_hint: Mapped[str | None] = mapped_column(String(8))
    remote_user_id: Mapped[str | None] = mapped_column(String(128))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_check_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class AccountEvent(Base):
    """4.1 audit trail of account actions taken by someone OTHER than the account
    holder (an admin resetting a password, changing a role...) plus sharing
    changes. The account holder is emailed about admin actions when they've
    opted out of sharing. Append-only; soft links (house convention)."""
    __tablename__ = "account_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # The account. NULL once that account is deleted (D-242): the row stays as a
    # count, without the person.
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    actor_id: Mapped[str | None] = mapped_column(String(36))          # who did it (None = CLI)
    action: Mapped[str] = mapped_column(String(32))
    detail: Mapped[str | None] = mapped_column(String(255))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)


class RefreshToken(Base):
    """A rotating refresh token for the mobile/API flow (SPEC-4 D-111). The
    opaque secret is shown to the client once; only its sha256 is stored, so a
    DB leak cannot mint sessions. Consumed-and-rotated on every refresh; a
    token is revocable individually (revoked_at) or en masse via User.token_version.
    Web sessions use a JWT cookie instead and don't create rows here."""
    __tablename__ = "refresh_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    user_agent: Mapped[str | None] = mapped_column(String(256))
    # D-287: a second step was passed when this began. Copied on every hand-over
    # (code, grant, refresh), never upgraded: app/second_step.py `passes`.
    mfa: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class OAuthClient(Base):
    """YONDER-107: an OAuth 2.1 client (claude.ai, Claude Code, the iOS app).
    Registered dynamically (RFC 7591, `source="dcr"`) or pre-registered with
    `app.cli oauth-client create` (`source="cli"`); the iOS app's client is
    built in (`source="builtin"`, D-194). Registering grants nothing by
    itself — every user still signs in and consents. `secret_hash` (sha256) is
    set only for confidential clients; public clients rely on PKCE."""
    __tablename__ = "oauth_clients"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    redirect_uris: Mapped[list] = mapped_column(JsonCol)
    secret_hash: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(8), default="dcr")      # dcr | cli | builtin
    # The built-in Run·dere app clients (D-194, D-223): their tokens count as
    # first-party and they skip the consent screen. Only startup sets it, never
    # registration (DCR or CLI).
    first_party: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_by: Mapped[str | None] = mapped_column(String(36))         # user id (None = DCR/CLI)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class OAuthCode(Base):
    """A single-use authorization code (≤60 s), bound to client + redirect_uri +
    PKCE challenge + user. Only its sha256 is stored. `grant_id` is filled when
    it's exchanged, so a replayed code can revoke the grant it produced."""
    __tablename__ = "oauth_codes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    redirect_uri: Mapped[str] = mapped_column(Text)
    code_challenge: Mapped[str] = mapped_column(String(128))
    scope: Mapped[str | None] = mapped_column(String(255))
    resource: Mapped[str | None] = mapped_column(String(512))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    grant_id: Mapped[str | None] = mapped_column(String(36))
    # D-287: as RefreshToken.mfa.
    mfa: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class OAuthGrant(Base):
    """One user's consent to one client — what Account → Connected apps lists.
    Holds the CURRENT rotating refresh token's sha256; `prev_refresh_hashes`
    keeps recently retired ones so a replayed (stolen) refresh token is
    recognised and revokes the whole grant. Sliding expiry: every refresh
    pushes `expires_at` out. `token_version` snapshots User.token_version so
    "sign out everywhere" also ends the grant."""
    __tablename__ = "oauth_grants"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    client_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    scope: Mapped[str | None] = mapped_column(String(255))
    resource: Mapped[str | None] = mapped_column(String(512))
    refresh_hash: Mapped[str | None] = mapped_column(String(64))
    prev_refresh_hashes: Mapped[list | None] = mapped_column(JsonCol)
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # D-287: as RefreshToken.mfa.
    mfa: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class PersonalApiToken(Base):
    """A personal API token (`ypat_…`) for non-OAuth clients (Claude Code,
    scripts). Created and revoked on the Account page, shown once,
    stored as sha256. Optional expiry; `token_version` snapshot as for grants."""
    __tablename__ = "personal_api_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    name: Mapped[str] = mapped_column(String(128))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # D-287: as RefreshToken.mfa.
    mfa: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # An admin chose to keep this one when they required a second step (SPEC-17 §3).
    mfa_waived: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class PasswordResetToken(Base):
    """One-time password-reset link (Phase 1a.1, D-117). Only the sha256 of the
    opaque token is stored; the link carries the plaintext. Single-use (used_at)
    and time-boxed (expires_at). Emailed when SMTP is configured, otherwise an
    admin generates and hands over the link from the Users page."""
    __tablename__ = "password_reset_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Artifact(Base):
    """Immutable content-addressed originals (D-15, Paperless pattern).
    Bytes live on disk under artifacts_dir/<sha256>; this row is the index."""
    __tablename__ = "artifacts"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    content_type: Mapped[str | None] = mapped_column(String(128))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    storage_path: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class HomeProfile(Base):
    """Effective-dated home config (D-07): a 2013 flight is judged against the
    home in force then. Only places you actually live are seeded here (OQ-01)."""
    __tablename__ = "home_profiles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # 3.2 (D-94): soft link to the person this home belongs to. NULL = the
    # deployment-wide default (backward compatible — the `self` traveller inherits
    # all NULL homes until a UI assigns them). Integer to match traveler_identities.id.
    traveler_id: Mapped[int | None] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(16))       # residence|home_airport|home_region
    label: Mapped[str] = mapped_column(String(128))
    # Airport/metro IATA for kind=home_airport. Matching also understands metro
    # codes (YTO covers YYZ+YTZ) — see resolve/home.py METRO_GROUPS.
    iata: Mapped[str | None] = mapped_column(String(3))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    radius_km: Mapped[float] = mapped_column(Float, default=50.0)   # OQ-02: tune
    country: Mapped[str | None] = mapped_column(String(2))
    effective_from: Mapped[str | None] = mapped_column(String(10))  # ISO date
    effective_to: Mapped[str | None] = mapped_column(String(10))
    notes: Mapped[str | None] = mapped_column(String(512))


class TravelerIdentity(Base):
    """Who the deployment's traveller are (D-22/RULE-10).

    AirTrail only holds the account holder's own flight history, so exactly one
    row is kind="self" — the person matching the AirTrail user — and everyone
    else is a guest. Names on tickets vary wildly ("NAKAMURA/KENJI MR",
    "K NAKAMURA"), so each identity carries aliases; matching is on normalised
    token sets (resolve/identity.py). Per-deployment personal config, managed
    in the admin UI, never hardcoded (same principle as HomeProfile).
    """
    __tablename__ = "traveler_identities"
    # D-265: names are unique per owner, not server-wide, so two people can
    # each have a guest called "Mum" (migration 0062). Not for two kinds of people:
    # - Someone in a household: a refusal would tell its other managers which names
    #   their owner has. The name is made free when they leave it
    #   (households._free_name, migration 0068).
    # - Someone who came with a linked trip: its host names them, and two of them may
    #   share a name (SPEC-14 §6.1, migration 0072).
    __table_args__ = (Index("uq_traveler_identities_owner_name", "owner_id", "display_name",
                            unique=True,
                            sqlite_where=text("link_id IS NULL AND household_id IS NULL"),
                            postgresql_where=text("link_id IS NULL AND household_id IS NULL")),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    display_name: Mapped[str] = mapped_column(String(128))
    # D-265: who this traveller belongs to (a user id, soft link): whoever made
    # them. NULL = nobody's, seen by admins only (house rule 2). Who can see a
    # traveller is scope.visible_traveler_ids.
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(8), default="guest")   # self | guest
    aliases: Mapped[list | None] = mapped_column(JsonCol, default=list)
    airtrail_user_id: Mapped[str | None] = mapped_column(String(64))
    # 3.2 (D-91): ISO-2 country code, used by the visa resolver (the `self`
    # traveller's nationality). NULL = visa research skipped with a visible prompt.
    nationality: Mapped[str | None] = mapped_column(String(2))
    # 4.0 (D-65): the traveller's own base currency — the one the discovery
    # currency resolver + calculator convert FROM on their trips. An EXPLICIT
    # profile choice (ISO-4217, e.g. "GBP"), independent of nationality and home.
    # NULL = fall back to the deployment default (TX_DISCOVERY_BASE_CURRENCIES).
    base_currency: Mapped[str | None] = mapped_column(String(3))
    # This person's own time zone (IANA, e.g. "Europe/London"): their "now" for
    # everything date-relative — Home, countdowns, Next up, upcoming/past
    # (YONDER-219, D-187). Set on the Travel profile; NULL = the server clock.
    timezone: Mapped[str | None] = mapped_column(String(64))
    # 3.2 (D-100): a generic guest is a roster placeholder — "someone is coming"
    # — NOT a modelled person. Minted by the trip "add a guest" quick-add. It
    # carries no profile/nationality and is deliberately EXCLUDED from discovery
    # and planning (see routes.discovery_travelers), so guest records never become
    # a dumping ground for considerations ("female guest", "old guest"). To make a
    # companion actually count, give them a real profile instead of a guest name.
    generic: Mapped[bool] = mapped_column(Boolean, default=False,
                                          server_default="0")
    notes: Mapped[str | None] = mapped_column(String(512))
    # SPEC-14 §6.1: set on a person who is only here because a linked trip names
    # them (a linked_trips id, soft link). Never offered in a picker, matched to a
    # name, brought into a household or listed to an admin, and deleted with the link.
    # Every query over travellers that isn't by a trip's roster leaves them out
    # (scope.own_people).
    link_id: Mapped[str | None] = mapped_column(String(36), index=True)
    # SPEC-16 (D-280): the household this person without a login belongs to (a
    # soft link). Its managers look after them (scope.can_act_for); `owner_id` is
    # the manager who added them, who gets them back when it closes. NULL once an
    # account is linked: from then on they are nobody's to manage.
    household_id: Mapped[str | None] = mapped_column(String(36), index=True)
    # SPEC-17 §3.2 (D-287): the manager who brought them into the household, or later
    # approved their login (a soft link), when, and how sure that is, as
    # `HouseholdMember.made_with`; "refused": that account said it wasn't them.
    # `scope.in_doubt` reads them.
    brought_by: Mapped[str | None] = mapped_column(String(36))
    brought_with: Mapped[str | None] = mapped_column(String(8))
    brought_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # D-289, D-294: the account whose own words each part is (users.id, soft
    # links): the discovery profile, the travel details above, the homes and the
    # packing profile. Once the account is unlinked only it ever sees them again.
    # NULL: whoever looks after the traveller entered them. Unlinked preferences
    # count only on trips where it had said yes, until someone else saves over
    # them. Rules, and the one place that reads these: app/trips/who.py.
    profile_user_id: Mapped[str | None] = mapped_column(String(36))
    details_user_id: Mapped[str | None] = mapped_column(String(36))
    homes_user_id: Mapped[str | None] = mapped_column(String(36))
    packing_user_id: Mapped[str | None] = mapped_column(String(36))


class Trip(Base):
    """Yonder 2.0 — an in-house trip. The first capability Yonder owns outright:
    trips no longer live only as AdventureLog collections. A trip is a named
    span with optional dates and free-text notes; its day-by-day contents are
    TripActivity rows.

    `source`/`external_ref` are forward hooks for 2.1 seeding (AirTrail first,
    then AdventureLog): `source` records where a seeded trip came from and
    `external_ref` the originating id, so a re-seed dedups instead of
    duplicating. A hand-made trip is source="manual" with no external_ref.
    source="resolver" (2.2.2) is minted by the commit stage alongside a NEW
    AdventureLog collection, when a flight closes a home-to-home journey that
    has no existing Yonder trip to auto-link to — the two systems should never
    disagree on whether a trip exists.
    source="linked" is the copy of a trip on another server (SPEC-14 §6). Its
    `owner_id` says whose copy it is and gives none of an owner's rights:
    app/scope.py checks `source` first.
    """
    __tablename__ = "trips"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(200))
    # ISO dates as strings (same style as HomeProfile.effective_from) — a trip
    # is planned in whole days, never to the second, and string dates sort and
    # compare correctly without a tz to reason about.
    start_date: Mapped[str | None] = mapped_column(String(10))
    end_date: Mapped[str | None] = mapped_column(String(10))
    notes: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16), default="manual")   # manual|airtrail|adventurelog|resolver|linked
    external_ref: Mapped[str | None] = mapped_column(String(128), index=True)
    # AdventureLog link (2.1): the collection this trip maps to. Kept separate
    # from external_ref (seed provenance) so a trip seeded FROM AirTrail can
    # still carry an AdventureLog collection id. Set by "Push to AdventureLog"
    # or entered by hand; the detail page links to it.
    adventurelog_collection_id: Mapped[str | None] = mapped_column(String(64))
    # 4.0 Phase 2 (D-121): the owning user. NULL = open/legacy (visible to all);
    # a manual trip is owned by its creator; a resolver-minted trip stays NULL
    # (D-119, no user context). Sharing is via TripMember. See app/scope.py.
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    # SPEC-10 (D-176): the ISO-4217 currency the trip's expense balances are shown
    # in. NULL = not chosen yet; the first expense's currency is used and saved.
    expense_currency: Mapped[str | None] = mapped_column(String(3))
    # D-259 Match my next trip: the trip's own theme (an editor's override, NULL =
    # use the proposal), and the theme the local model proposed from its
    # destinations and months, with the fingerprint of what it was made from.
    theme: Mapped[str | None] = mapped_column(String(32))
    theme_suggestion: Mapped[str | None] = mapped_column(String(32))
    theme_suggestion_key: Mapped[str | None] = mapped_column(String(40))
    # D-269: a cancelled trip is kept whole. `cancelled_at` overrides the
    # date-derived status; NULL = not cancelled. `cancelled_by` is a user id
    # (soft link) and `cancel_reason` is the person's own free text.
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[str | None] = mapped_column(String(36))
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class TripMember(Base):
    """4.0 Phase 2 (D-121): a user a trip is shared with. v1 = "member = full
    access" (view + edit); `role` reserves viewer/editor for later. The owner
    isn't listed here — ownership is `Trip.owner_id`."""
    __tablename__ = "trip_members"
    __table_args__ = (UniqueConstraint("trip_id", "user_id", name="uq_trip_member"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    role: Mapped[str] = mapped_column(String(16), default="member")
    # D-300: made because the owner shares new trips with their household, and ends when
    # either of them leaves it. False: made by hand, also when it began the other way.
    via_household: Mapped[bool] = mapped_column(Boolean, default=False,
                                                server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TripShareRequest(Base):
    """D-285: a trip's owner asks someone they don't know here, by the exact
    username or email they typed. `user_id` is the account that matched, or NULL;
    the owner is never told which (app/trip_sharing.py). `answer` is NULL,
    "accepted" or "declined"."""
    __tablename__ = "trip_share_requests"
    __table_args__ = (UniqueConstraint("trip_id", "typed", name="uq_trip_share_request"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    requested_by: Mapped[str] = mapped_column(String(36), index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    typed: Mapped[str] = mapped_column(String(255))
    answer: Mapped[str | None] = mapped_column(String(16))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class TripLink(Base):
    """SPEC-14 §5.1 (D-272): one person on another server who was invited to a
    trip. Not an account: it can't sign in and is in no list of users. Only
    app/trip_links.py reads or writes this table.

    Three states. **Invited**: `code_hash` is set and `credential_hash` isn't.
    **Joined**: both are, the code's so that a lost answer to Join can be asked
    for again. **Ended**: `ended_at`, `credential_hash` and nothing else, not even
    the trip, so that the guest's server is told once more that it ended (410)
    and deletes its copy. Codes and credentials themselves are never stored."""
    __tablename__ = "trip_links"
    # One link per traveller of a trip. A viewer's `traveler_id` is NULL, which
    # doesn't count as equal to another.
    __table_args__ = (UniqueConstraint("trip_id", "traveler_id", name="uq_trip_link_traveler"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str | None] = mapped_column(String(36), index=True)
    role: Mapped[str | None] = mapped_column(String(16))             # viewer | traveller
    details: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    name: Mapped[str | None] = mapped_column(String(128))            # what the owner calls them
    traveler_id: Mapped[int | None] = mapped_column(Integer)
    code_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    code_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    credential_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    # Said by the guest's server. Shown to the owner, believed and fetched by nobody.
    guest_name: Mapped[str | None] = mapped_column(String(128))
    guest_server_id: Mapped[str | None] = mapped_column(String(64))
    guest_server: Mapped[str | None] = mapped_column(String(255))
    created_by: Mapped[str | None] = mapped_column(String(36))
    # SPEC-17 §3.2 (D-287): "step" when the session that made it, or later kept
    # it, had passed the person's own second step; "paused" until they say.
    # NULL: only a password. app/trip_links.py `paused` reads it.
    made_with: Mapped[str | None] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TripLinkEdit(Base):
    """SPEC-14 §9: one change somebody on another server made to a trip here, written in
    the same transaction as the change. Only app/link_edits.py reads or writes this table.

    It answers three questions: was this request applied before (`request_id`, the guest
    server's own, once per link, and `body_hash`), who changed an item last, and how much
    has this link added. It holds nothing of what the change said. `traveler_id` is who the
    link was made for: the link itself forgets them when it ends."""
    __tablename__ = "trip_link_edits"
    __table_args__ = (UniqueConstraint("link_id", "request_id", name="uq_trip_link_edit"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    link_id: Mapped[str] = mapped_column(String(36))
    request_id: Mapped[str] = mapped_column(String(64))
    body_hash: Mapped[str] = mapped_column(String(64))
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    activity_id: Mapped[str] = mapped_column(String(36))
    traveler_id: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(16))                  # app/link_edits.ACTIONS
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class LinkedTrip(Base):
    """SPEC-14 §6.1 (D-272): a trip on another server that a person here joined,
    the other end of that server's `trip_links`. Only app/linked_trips.py reads or
    writes this table.

    `state`:
    - `joining`     the invitation was sent to the host and no trip has come yet;
    - `ok`          the last answer was good;
    - `unreachable` it wasn't: the copy stays and asking backs off;
    - `refused`     the host doesn't know the credential (401): the copy stays and
                    nobody asks again until the person says so;
    - `changed`     another server answers at this address: the same, until the
                    person confirms it (`seen_server_id`);
    - `ended`       the host said so (410). The copy and the credential are gone and
                    the row is only the notice to the person, until they close it.

    `credential_ct` is encrypted and bound to the row (D-151). `invite_hash` is a
    digest of the invitation, so joining again finds the same credential.
    `costs` is what the host sent of the person's own costs, with this copy's people in it
    (D-298): shown as it is and never added up.
    `claim` and `claim_until` let one request or process at a time talk to the host
    and write the copy. `editing`: the host takes this person's changes (§9). `you` is
    what the host calls them among the trip's people. `last_error` is one of this server's own codes, never
    anything the host said."""
    __tablename__ = "linked_trips"
    __table_args__ = (UniqueConstraint("user_id", "invite_hash", name="uq_linked_trip_invite"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    trip_id: Mapped[str | None] = mapped_column(String(36), unique=True, index=True)
    host_url: Mapped[str] = mapped_column(String(300))
    host_server_id: Mapped[str | None] = mapped_column(String(36))
    seen_server_id: Mapped[str | None] = mapped_column(String(36))
    role: Mapped[str | None] = mapped_column(String(16))             # viewer | traveller
    editing: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    you: Mapped[str | None] = mapped_column(String(32))
    # Up to 1 MB, so read only by the Costs of its own trip (linked_trips.costs).
    costs: Mapped[dict | None] = mapped_column(JsonCol, deferred=True)
    # Where the person says they are going, for their own Discover and packing (D-297).
    places: Mapped[dict | None] = mapped_column(JsonCol)
    name: Mapped[str | None] = mapped_column(String(200))            # the trip's, for a notice
    credential_ct: Mapped[str | None] = mapped_column(Text)
    invite_hash: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="joining")
    last_error: Mapped[str | None] = mapped_column(String(32))
    failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    etag: Mapped[str | None] = mapped_column(String(128))
    refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tried_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    claim: Mapped[str | None] = mapped_column(String(32))
    claim_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TripTraveler(Base):
    """Yonder 3.2 (D-94) — who is on a trip. A structured association replacing
    the old free-text `traveling_with` hint: each row links a trip to a
    TravelerIdentity with a role. Discovery reads the roster to look up each
    person's DiscoveryProfile/PackingProfile and the `self` traveller's
    nationality (visa resolver). `traveling_with` is now derived from this
    roster (D-96), not entered on a profile."""
    __tablename__ = "trip_travelers"

    trip_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True)
    traveler_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(String(16), default="companion")  # self|companion
    # SPEC-16 §6: a household manager linked this person's new account, and the
    # trip belongs to someone outside the household. Until its owner agrees, the
    # account gets nothing from this row (scope.open_roster): they stay a name.
    awaiting_owner: Mapped[bool] = mapped_column(Boolean, default=False,
                                                 server_default="0")
    # D-289: when this person agreed that their preferences count on this trip,
    # or said no. Both NULL = not answered. A row starts unanswered unless the
    # person put themself on the trip (who.add_to_roster). A "no" beside a yes is
    # a no, and it holds for as long as the row does. Who counts is
    # who.preference_split's to say; only the person ever sees a "no".
    prefs_yes_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    prefs_no_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RosterWait(Base):
    """A trip's owner has not agreed to this person's account, and the roster row
    that said so (`TripTraveler.awaiting_owner`) is gone: taken off the trip, or
    the trip deleted. Kept so that adding them again waits too (SPEC-16 §6). Read
    by who.waits_for; shown to nobody. Soft links."""
    __tablename__ = "roster_waits"

    owner_id: Mapped[str] = mapped_column(String(36), primary_key=True)     # the trip's; "" for none
    traveler_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TripActivity(Base):
    """One entry on a trip's timeline — a flight, a hotel night, a dinner, a
    note. The type-specific fields stay in one `values` JSON blob rather than
    columns: the activity-type registry (app/trips/types.py) is the contract for
    what each type carries, mirroring how TravelItem keeps its envelope in JSON
    instead of a second, drifting column set.

    `starts_at` is a denormalized copy of values["when"] kept only so the
    timeline can order and day-group in the database; an activity with no date
    stores "" and sorts last ("Date not set")."""
    __tablename__ = "trip_activities"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("trips.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(24))
    starts_at: Mapped[str | None] = mapped_column(String(32), index=True)
    values: Mapped[dict] = mapped_column(JsonCol, default=dict)
    # Yonder 2.2.0: the canonical_key of the capture this activity was logged
    # from, or NULL for a hand-made one. The commit stage upserts on
    # (trip_id, source_item_key) so a re-committed / re-captured booking updates
    # in place instead of duplicating (migration 0009).
    source_item_key: Mapped[str | None] = mapped_column(String(512), index=True)
    # 4.2.x: where it is — located points (+ a road trip's route line), derived
    # from `values` on save or from a capture's payload (app/trips/geo.py,
    # migration 0029). NULL = not located yet.
    geo: Mapped[dict | None] = mapped_column(JsonCol, nullable=True)
    # 5.1 (D-252, SPEC-8 §16): a PROPOSED time beside the firm one above. ISO
    # local "YYYY-MM-DDTHH:MM", one proposal per item, last write wins; it
    # changes nothing until someone locks it in. `proposed_by` is a user id, or
    # `who.author` for someone without an account here (SPEC-14 §9), and NULL
    # for one the server seeded (a hotel's 3 PM / 11 AM). The status is
    # derived from which times are set, never stored (migration 0060).
    proposed_start: Mapped[str | None] = mapped_column(String(16))
    proposed_end: Mapped[str | None] = mapped_column(String(16))
    proposed_by: Mapped[str | None] = mapped_column(String(36))
    proposed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # D-268: a cancelled item stays on the timeline, marked, and counts for
    # nothing (app/trips/proposals.counts). NULL = not cancelled.
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[str | None] = mapped_column(String(36))
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


@event.listens_for(TripActivity, "before_insert")
def _seed_hotel_times(_mapper, _conn, target) -> None:
    """D-252: a date-only hotel gets its tentative check-in/out as a proposal
    when it's created, whichever path creates it — and never on an update."""
    from app.trips.proposals import seed_hotel_times
    seed_hotel_times(target)


class TripActivityTraveler(Base):
    """4.1 — which of the trip's travellers an activity is for (migration 0025).
    NO rows for an activity = everyone on the trip, the default, so a solo trip
    or a shared dinner never needs tagging. Only ids on the trip's roster are
    ever stored (app/trips/who.py); removing someone from the roster or deleting
    the activity removes their rows. Soft links, no DB FK."""
    __tablename__ = "trip_activity_travelers"

    activity_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    traveler_id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)


class RuleSetting(Base):
    """D-25: rule logic is code (rules.py registry), rule ENABLEMENT is data.
    Seeded from the registry at startup; SQLAdmin over this table is the
    management UI. mode: enforce | audit | off."""
    __tablename__ = "rule_settings"

    rule_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    mode: Mapped[str] = mapped_column(String(8), default="enforce")
    note: Mapped[str | None] = mapped_column(String(512))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class DiscoveryRun(Base):
    """Yonder 3.0 — one Discovery research pass over a Trip (D-63). Unlike the
    in-memory review job registry (app/review/jobs.py), a Discovery run is a
    DURABLE row: research is quality-paced and minutes-to-hours long, and its
    output must survive a container restart. The background thread writes
    phase/done/total here; the poll panel reads them. A run orphaned by a
    restart is marked `failed` on next poll rather than vanishing.

    `params` snapshots what the run was launched against — the topic set and the
    derived place set (D-62) — so the run is reproducible and auditable after the
    trip's activities later change."""
    __tablename__ = "discovery_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # Soft link, plain indexed column (same convention as travel_items.trip_id —
    # no DB FK; the trips delete route is responsible for cleanup).
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    # 4.1: Discover is per person (migration 0026) — whose run/finding/exclusion
    # this is. NULL = auth-off single-user mode (same rule as packing, D-123).
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(12), default="running", index=True)  # running|done|failed|cancelled
    phase: Mapped[str | None] = mapped_column(String(128))
    done: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer, default=0)
    params: Mapped[dict | None] = mapped_column(JsonCol)
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DiscoveryFinding(Base):
    """Yonder 3.0 — one researched topic for one place, held on Yonder for human
    review/edit/approve BEFORE it is pushed to AdventureLog (D-63). Follows the
    TravelItem envelope philosophy: the rendered `body_md` is what crosses to an
    AdventureLog Note; structured `data` (currency rates, a weather series) rides
    alongside for rich in-Yonder rendering (e.g. the currency calculator, D-65).

    Idempotency is on (trip_id, topic, place_key), enforced in app code — a re-run
    or a steerable single-topic re-run (D-71) upserts in place instead of
    duplicating (same app-enforced-uniqueness pattern as trip_activities, 0009).
    `steer_note` records the operator's correction fed into the resolver prompt on
    a re-run, for provenance."""
    __tablename__ = "discovery_findings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_id: Mapped[str | None] = mapped_column(String(36), index=True)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    # 4.1: Discover is per person (migration 0026) — whose run/finding/exclusion
    # this is. NULL = auth-off single-user mode (same rule as packing, D-123).
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    topic: Mapped[str] = mapped_column(String(24), index=True)  # weather|currency|visa|...
    scope: Mapped[str] = mapped_column(String(8))               # country|city
    place_key: Mapped[str] = mapped_column(String(128))          # "US" | "US:Glendale"
    status: Mapped[str] = mapped_column(String(12), default="draft")  # draft|approved|edited|rejected
    body_md: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JsonCol)
    sources: Mapped[list | None] = mapped_column(JsonCol)
    confidence: Mapped[str | None] = mapped_column(String(8))    # high|medium|flagged
    resolver: Mapped[str | None] = mapped_column(String(32))
    steer_note: Mapped[str | None] = mapped_column(Text)
    ttl_seconds: Mapped[int | None] = mapped_column(Integer)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    adventurelog_note_id: Mapped[str | None] = mapped_column(String(64))


class DiscoveryItem(Base):
    """Run·dere 4.5 — one place, event or activity inside a Food & Drink or
    Events & Activities finding (Discovery 2.0, YONDER-147).

    A finding is the city's write-up; its items are the rows people sort, hide
    and add to the timeline, so each needs its own identity. Items belong to a
    finding and are re-synced whenever that finding is regenerated
    (discover/items.py): matched by name, a row keeps what the person did with
    it (hidden, edited, added to the timeline); rows the new result no longer
    has are dropped unless the person touched them.

    `kind` is the fine type — restaurant/cafe/bar/pub/brewery/… for food,
    `event` or `activity` for events. Dates are ISO strings like the rest of
    the schema; `when_text` keeps the source's own wording ("12–14 Oct")."""
    __tablename__ = "discovery_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    finding_id: Mapped[str] = mapped_column(String(36), index=True)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    topic: Mapped[str] = mapped_column(String(24))               # food | events
    place_key: Mapped[str] = mapped_column(String(128))          # the finding's city key
    kind: Mapped[str] = mapped_column(String(24))
    name: Mapped[str] = mapped_column(String(300))
    neighbourhood: Mapped[str | None] = mapped_column(String(200))
    address: Mapped[str | None] = mapped_column(String(500))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    website: Mapped[str | None] = mapped_column(String(2000))
    what_to_get: Mapped[str | None] = mapped_column(Text)       # food: the dish/drink to order
    price_tier: Mapped[int | None] = mapped_column(Integer)      # food: 1–4
    starts_on: Mapped[str | None] = mapped_column(String(16))    # event: YYYY-MM-DD[THH:MM]
    ends_on: Mapped[str | None] = mapped_column(String(16))
    when_text: Mapped[str | None] = mapped_column(String(200))
    venue: Mapped[str | None] = mapped_column(String(300))
    details: Mapped[str | None] = mapped_column(Text)            # why go / what it is
    duration: Mapped[str | None] = mapped_column(String(100))    # activity
    booking: Mapped[bool | None] = mapped_column(Boolean)        # activity/food: book ahead
    sources: Mapped[list | None] = mapped_column(JsonCol)
    extra: Mapped[dict | None] = mapped_column(JsonCol)          # anything else the source had
    origin: Mapped[str] = mapped_column(String(12), default="local")   # local | agent
    agent: Mapped[str | None] = mapped_column(String(128))
    hidden: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    hidden_reason: Mapped[str | None] = mapped_column(String(16))  # not_my_thing | closed | been_there
    edited: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    activity_id: Mapped[str | None] = mapped_column(String(36))  # added to the timeline as
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class PackingProfile(Base):
    """Yonder 3.1 — the "ask once" packing preferences (SPEC-3.1-planning.md §3).

    Real preferences that can't be derived from a trip — bag setup, laundry
    comfort, climate tolerance, style constraints, must-haves, clothing variant.
    Scaffolded per-traveller via `traveler_id` (D-82), but Yonder has no multi-user
    yet, so 3.1 uses the single `self` traveller. Preferences live in `values` as a
    JSON blob — same convention as TripActivity.values — so adding a preference is
    a data change, not a migration. Managed in the admin UI like HomeProfile /
    TravelerIdentity (never hardcoded)."""
    __tablename__ = "packing_profiles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # Soft link to a TravelerIdentity (plain column, house convention). NULL = the
    # deployment-wide default profile used while Yonder is single-user. 3.2 (D-94):
    # Integer to match traveler_identities.id — migration 0014 converts the legacy
    # String(36) column (always NULL to date) to the coherent type.
    traveler_id: Mapped[int | None] = mapped_column(Integer, index=True)
    values: Mapped[dict] = mapped_column(JsonCol, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class DiscoveryProfile(Base):
    """Yonder 3.2 (D-89) — the "ask once" discovery preferences, peer of
    PackingProfile and following the same proven pattern: nullable `traveler_id`
    soft-linked to TravelerIdentity (NULL = deployment-wide default while
    single-user), preferences in a `values` JSON blob so adding a field is a data
    change, never a migration (D-82). Exactly one per person (D-95).

    Constraint-first (D-87): the blob captures what to SKIP (dietary restrictions,
    cuisine dislikes, budget ceiling, mobility) and what to ADD (drink/activity
    interests) — never affinities inferred from origin or history (D-93). The
    resolvers read the sections they care about and shape their SearXNG queries
    and Ollama prompts accordingly. A blank profile means "show everything"."""
    __tablename__ = "discovery_profiles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # Soft link to a TravelerIdentity (house convention, Integer to match the PK).
    # NULL = the deployment-wide default profile used while Yonder is single-user.
    traveler_id: Mapped[int | None] = mapped_column(Integer, index=True)
    values: Mapped[dict] = mapped_column(JsonCol, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class PackingPlan(Base):
    """Yonder 3.1 — one generated Packing Plan for a trip (peer of DiscoveryRun).

    The plan is an aggregation of the deterministic engine's passes: it records the
    chosen archetypes + scores, the derived context snapshot, the pre-flight
    warnings, and the IN-TRIP tasks the packing math implies (laundry cadence,
    etc. — D-83). The checklist lines themselves are PackingItem rows."""
    __tablename__ = "packing_plans"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    # 4.0 Phase 2 (D-123): packing is PER-USER — a plan belongs to the viewing
    # user, keyed by (trip_id, user_id). No cross-visibility between travellers.
    # NULL = legacy/auth-off shared plan. Discovery, by contrast, stays trip-wide.
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(12), default="running", index=True)
    archetypes: Mapped[dict | None] = mapped_column(JsonCol)   # chosen + scores
    # 3.2.1: the operator's explicit archetype choice (list of ids), overriding
    # auto-detection — Banff can be ski OR city depending on the trip, so the guess
    # is confirmable/adjustable. NULL/empty = auto-detect; carried forward across
    # plain re-generates so the choice sticks.
    manual_archetypes: Mapped[list | None] = mapped_column(JsonCol)
    # 5.0 (SPEC-5 §6.10, D-232): the Bag ids picked for this trip, carried
    # forward like manual_archetypes. NULL/empty = none picked, so the list
    # suggests one.
    bag_ids: Mapped[list | None] = mapped_column(JsonCol)
    context: Mapped[dict | None] = mapped_column(JsonCol)      # derived inputs snapshot
    warnings: Mapped[list | None] = mapped_column(JsonCol)
    tasks: Mapped[list | None] = mapped_column(JsonCol)        # in-trip actions
    error: Mapped[str | None] = mapped_column(Text)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PackingItem(Base):
    """Yonder 3.1 — one checklist line of a Packing Plan (peer of DiscoveryFinding).

    Idempotent on (trip_id, item_key): a re-generate upserts in place and PRESERVES
    the human states (packed = ticked off, removed = you dropped it), refreshing
    only draft rows — the same review-survives-regeneration rule as Discovery
    (D-63). `omitted` is the engine's own "left behind" decision (with a reason and
    optional swap) — shown, never hidden (D-83)."""
    __tablename__ = "packing_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    plan_id: Mapped[str | None] = mapped_column(String(36), index=True)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    # 4.0 Phase 2 (D-123): per-user, like its PackingPlan. Idempotency is now on
    # (trip_id, user_id, item_key). NULL = legacy/auth-off.
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    item_key: Mapped[str] = mapped_column(String(64), index=True)   # "clothing:quick_dry_top"
    label: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(16), index=True)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    # carry_on | checked | backpack (the engine's generic guess), OR a specific
    # Bag.id once the owner has a bag inventory and assigns one to this line —
    # single column, widened (was 12) to hold a Bag slug id alongside the
    # generic values (see Bag below).
    bag: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(String(256))
    source: Mapped[str | None] = mapped_column(String(16))          # template|modifier|must_have|...
    swap_for: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(12), default="draft")  # draft|packed|removed|omitted
    # A human hand-edit (quantity/bag/label/a fully custom line) — orthogonal to
    # `status`. Once true, a re-generate never overwrites or prunes this row,
    # the same durability `packed`/`removed` already get (D-63 review-survives-
    # regeneration), so e.g. a quantity tweak on a still-"draft" row sticks.
    edited: Mapped[bool] = mapped_column(Boolean, default=False)
    # 5.0 (SPEC-5 §6.6, D-231): the owned item this line is, a soft link to
    # InventoryItem.id (no FK, house rule 3). NULL = a hand-typed line, a
    # pre-5.0 line, or a "Suggested — not in your inventory" one.
    inventory_item_id: Mapped[str | None] = mapped_column(String(36), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class PackingCatalogItem(Base):
    """Yonder 3.1 — the packing item catalog as EDITABLE data (D-84).

    Seeded from planning/data/items.json at startup — JSON is the shipped DEFAULT,
    exactly as RuleSetting seeds from the rules registry (new items in a release
    appear; existing rows are left alone so owner edits survive). Thereafter the DB
    is truth and the owner manages items through the admin UI, never by editing
    JSON. The Planning engine reads its item catalog from here.

    `id` is the stable item key referenced by archetypes.json ("quick_dry_top").
    `enabled` lets an item be retired without deleting it (and orphaning an
    archetype reference)."""
    __tablename__ = "packing_catalog_items"

    # Owner-facing PK is a slug referenced by archetypes.json. The seed sets it
    # from items.json keys; a NEW item added in the admin auto-derives it from the
    # label (SQLAdmin drops the PK from the create form, so it would otherwise
    # insert NULL — the D-84 catalog-add bug).
    id: Mapped[str] = mapped_column(String(64), primary_key=True,
                                    default=_slug_from_label)
    label: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(16), index=True)
    bag: Mapped[str] = mapped_column(String(12), default="carry_on")   # carry_on|checked
    weight_g: Mapped[int] = mapped_column(Integer, default=0)
    tags: Mapped[list | None] = mapped_column(JsonCol, default=list)
    variants: Mapped[dict | None] = mapped_column(JsonCol, default=dict)  # {masc,fem,neutral}
    # 5.0 (SPEC-5 §6.3, D-229): which questionnaire answers seed this item into
    # a new inventory, for which clothing styles, and how many. NULL `seed` =
    # not yet filled from items.json (seed_catalog fills it once); [] = the
    # owner cleared it, so no answer seeds it.
    seed: Mapped[list | None] = mapped_column(JsonCol)
    styles: Mapped[list | None] = mapped_column(JsonCol)      # NULL = every style
    seed_qty: Mapped[int | None] = mapped_column(Integer)     # NULL = 1
    minimal: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # 5.0 (D-232): rough packed size in litres. NULL = the items.json estimate,
    # else the category default (planning.bags.volume_for).
    volume_l: Mapped[float | None] = mapped_column(Float)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class InventoryItem(Base):
    """Run·dere 5.0 — something a person owns and packs (SPEC-5 §6.6, D-127).

    Packing lists draw only from here (D-231): the catalogue is the vocabulary,
    the inventory is what this person actually has. Seeded by the packing
    questionnaire (D-229), then edited by hand. Own-only, like the journal
    (scope.own_filter): sharing a trip never shows someone's inventory.

    `type_key` is the catalogue item it came from (PackingCatalogItem.id, a soft
    link), so the engine can match a need to it; NULL for a hand-made item,
    which the engine matches by `tags`. `kind`, `usage_rate`,
    `reorder_threshold` and `reorder_url` are unused until 5.x (P14,
    D-128/D-129): they're here so consumables don't need another migration."""
    __tablename__ = "inventory_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    type_key: Mapped[str | None] = mapped_column(String(64), index=True)
    label: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(16), index=True)
    tags: Mapped[list | None] = mapped_column(JsonCol, default=list)
    quantity: Mapped[int] = mapped_column(Integer, default=1)       # how many owned
    must_have: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # 5.0 (D-232): the person's own packed size in litres; NULL = the
    # catalogue's estimate for its type_key, else the category default.
    volume_l: Mapped[float | None] = mapped_column(Float)
    brand: Mapped[str | None] = mapped_column(String(64))
    notes: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    kind: Mapped[str | None] = mapped_column(String(12))           # consumable | durable
    usage_rate: Mapped[dict | None] = mapped_column(JsonCol)
    reorder_threshold: Mapped[int | None] = mapped_column(Integer)
    reorder_url: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class PackingTemplate(Base):
    """Run·dere 5.0 — a person's own packing template (SPEC-5 §6.5, D-230):
    "my beach kit". `type_key` is one of planning/data/templates.json's types,
    which says when the engine suggests it; `keyword` is the trip word a
    `custom` template matches. Own-only, like the inventory."""
    __tablename__ = "packing_templates"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    type_key: Mapped[str] = mapped_column(String(32), index=True)
    name: Mapped[str] = mapped_column(String(128))
    keyword: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class PackingTemplateItem(Base):
    """One line of a PackingTemplate: an inventory item, and optionally how
    many (NULL = the engine's quantity). Soft links to both (house rule 3): it
    carries no owner of its own and is reached only through its template, and
    deleting either side removes the line."""
    __tablename__ = "packing_template_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    template_id: Mapped[str] = mapped_column(String(36), index=True)
    inventory_item_id: Mapped[str] = mapped_column(String(36), index=True)
    quantity: Mapped[int | None] = mapped_column(Integer)


class Bag(Base):
    """Yonder 3.9.2 — the owner's actual bag inventory (the 3 backpacks, the
    carry-on, the checked suitcase — with real capacities), parallel to and
    independent from what goes IN a bag (PackingItem/PackingCatalogItem). Not
    the Packing Profile (that's trip-preference config, D-73..D-85) — this is
    a plain inventory, managed in the admin like PackingCatalogItem (D-84).

    `id` is a slug from the label (same convention as PackingCatalogItem) so a
    PackingItem can soft-link to a specific bag via its own `bag` column
    (generic carry_on/checked/backpack until the owner has bags to assign,
    then a real Bag.id) without a second column.

    5.0 (SPEC-5 §6.6, P6): bags are the luggage part of a person's inventory,
    owned by `user_id` and own-only (scope.own_filter). Rows from before 5.0
    stay ownerless, so only admins see them. A new bag's id is a uuid, not
    the label's slug: two people's "Carry-on" would otherwise collide, and a
    slug could equal a generic value ("carry_on"). Older slug ids still work."""
    __tablename__ = "bags"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    label: Mapped[str] = mapped_column(String(64))          # "Osprey Farpoint 40"
    kind: Mapped[str] = mapped_column(String(16), default="backpack",
                                      index=True)            # backpack|suitcase|personal_item
    capacity: Mapped[str | None] = mapped_column(String(32))  # "40L", "22in carry-on", freeform
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class PhrasebookPhrase(Base):
    """Yonder 3.6 — the traveller phrasebook as EDITABLE data.

    Seeded from discover/data/phrases.json at startup (JSON = shipped default,
    same idempotent contract as the packing catalog); thereafter the DB is truth
    and the owner edits phrases in the admin. ONE row per (language, phrase key).

    `source` distinguishes the human-VETTED skeleton (L2) from LLM-GENERATED
    fallbacks — regional languages the vetted set lacks (Kannada, etc.). Generated
    rows are PERSISTED so (a) the owner can review and PROMOTE them to `vetted`
    with one edit, turning the fallback into a curation pipeline, and (b) a re-run
    REUSES them instead of regenerating. Resolvers render generated phrases under a
    flag; a vetted row is rendered plain."""
    __tablename__ = "phrasebook_phrases"

    # PK is `{lang}:{key}` (e.g. "de:hello"); auto-derived on an admin create,
    # since SQLAdmin drops the PK from the create form (would insert NULL).
    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=_phrase_id)
    lang_code: Mapped[str] = mapped_column(String(12), index=True)
    phrase_key: Mapped[str] = mapped_column(String(24))
    text: Mapped[str] = mapped_column(String(200))
    pronunciation: Mapped[str | None] = mapped_column(String(200), default="")
    source: Mapped[str] = mapped_column(String(12), default="vetted")   # vetted|generated
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)
    __table_args__ = (UniqueConstraint("lang_code", "phrase_key",
                                       name="uq_phrasebook_lang_key"),)


class RegionalLanguage(Base):
    """Yonder 3.6 — the region→language map as EDITABLE data.

    Seeded from discover/data/regional_languages.json at startup; thereafter
    owner-edited in the admin. ONE row per (country, region, language). The
    regional-language resolver surfaces these for a city whose geocoded region
    matches, BEYOND the national official set (Karnataka→Kannada, etc.). `region`
    is stored as entered and lower-cased at read time, so the owner types
    "Karnataka", not "karnataka"."""
    __tablename__ = "regional_languages"

    id: Mapped[str] = mapped_column(String(80), primary_key=True,
                                    default=_region_lang_id)
    country: Mapped[str] = mapped_column(String(2), index=True)
    region: Mapped[str] = mapped_column(String(64))
    lang_code: Mapped[str] = mapped_column(String(12))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)
    __table_args__ = (UniqueConstraint("country", "region", "lang_code",
                                       name="uq_regional_lang"),)


class DiscoveryExclusion(Base):
    """A derived place the operator chose NOT to research for a trip — a layover
    city they only pass through, a mis-geocoded stop (SPEC-3-discovery.md §1).

    `place_key` is the DerivedPlace identity shown in the "What Yonder found"
    viewer ("DE:Frankfurt" for a city, "DE" for a country-only place). A run
    filters excluded places out of the derived set before planning; the toggle in
    the viewer adds/removes rows here. Plain soft link on trip_id, app-enforced
    uniqueness on (trip_id, place_key) — same convention as the other tables."""
    __tablename__ = "discovery_exclusions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    # 4.1: Discover is per person (migration 0026) — whose run/finding/exclusion
    # this is. NULL = auth-off single-user mode (same rule as packing, D-123).
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    place_key: Mapped[str] = mapped_column(String(128), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class JournalEntry(Base):
    """Yonder 4.x — a travel journal entry (SPEC-6). A quick, first-person, dated
    note the traveller AUTHORS — the counter-weight to the rest of Yonder, which
    is captured structured data run through extract→resolve→commit. A journal
    entry is deliberately NOT a TravelItem or a TripActivity (D-131): it never
    touches that pipeline or the rules engine, carries no type contract, and is
    strictly personal (own-only scope, D-134) — sharing a trip never exposes a
    co-traveller's journal.

    Organising axis is `entry_date`, the day the entry is ABOUT — you write up
    yesterday's hike over breakfast (D-132). `captured_at` keeps the true device
    timestamp for provenance and intra-day ordering, and is the minimum "time
    context" every entry carries alongside `entry_date` (D-142). Geo
    (`place_lat`/`place_lon`, later `place_label`) is best-effort — captured
    automatically on mobile when permitted, opportunistic in the browser, never
    required, and never blocks a save.

    Standalone-capable: `trip_id` is nullable and set later by an explicit
    attach action (D-133); a field note can precede any trip. An entry belongs to
    exactly ONE trip at a time — to use the same note against another trip the
    author DUPLICATES it (`duplicated_from` records the fork) and attaches the
    copy. Soft link on trip_id (plain indexed column, no DB FK — house
    convention; the trip delete route clears dangling links).

    `owner_id` is set by every authenticated write; it is nullable only so the
    pre-auth / auth-off single-user world (user is None) can still write. The
    own-only scope filter (app/scope.py) shows an entry to its author and admins
    only."""
    __tablename__ = "journal_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    entry_date: Mapped[str] = mapped_column(String(10), index=True)  # ISO date, the day it is ABOUT
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # The IANA zone it was written in, so its time reads as the writer's clock
    # did (D-224). NULL on older rows: worked out from place_lat/lon on read.
    captured_tz: Mapped[str | None] = mapped_column(String(64))
    trip_id: Mapped[str | None] = mapped_column(String(36), index=True)  # soft link; attach later
    body: Mapped[str] = mapped_column(Text, default="")
    values: Mapped[dict] = mapped_column(JsonCol, default=dict)  # mood, tags[], place label…
    place_lat: Mapped[float | None] = mapped_column(Float)
    place_lon: Mapped[float | None] = mapped_column(Float)
    place_label: Mapped[str | None] = mapped_column(String(256))
    # GPS accuracy in metres, as for expenses (parity, YONDER-212 follow-up).
    place_accuracy_m: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(16), default="api")  # mobile|web|share|api
    duplicated_from: Mapped[str | None] = mapped_column(String(36), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class SavedPlace(Base):
    """Run·dere 4.7 — a place the person saved from a Google/Apple Maps link
    before deciding which trip, or when, it belongs to (YONDER-200, D-166).

    Deliberately NOT a TravelItem: a place link is a deterministic parse, not an
    extraction, so it never enters the capture→extract→resolve→review queue the
    bookings use (D-167). Filing it to a trip makes a (possibly undated) timeline
    activity and records a SavedPlaceFiling; the place stays in the library and
    can go onto other trips too (SPEC-11 D-212).

    Own-only, like the journal: `owner_id` is set by every authenticated write
    and only its owner sees the row. `place_key` (provider:id, or provider:name:
    rounded coords) makes re-saving the same place idempotent per owner. The
    server looks nothing up for this row: `address`/`category` are whatever the
    client (iOS MapKit) or the optional Photon step supplied (D-146)."""
    __tablename__ = "saved_places"
    # One row per place per owner, enforced by the database (D-169): two requests
    # saving the same place at once cannot both insert. (A NULL owner — the auth-off
    # single-user world — is not covered by a unique index; the service checks.)
    __table_args__ = (Index("uq_saved_places_owner_key", "owner_id", "place_key",
                            unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    place_key: Mapped[str] = mapped_column(String(200))
    name_key: Mapped[str] = mapped_column(String(200), default="", index=True)  # near-duplicate check
    # saved = in the library; dismissed = the person removed it, kept as a
    # tombstone (D-169) so re-importing a list never re-adds it. `filed` was the
    # old consumed state; filing no longer changes the status (D-212).
    status: Mapped[str] = mapped_column(String(10), default="saved", server_default="saved",
                                        index=True)
    name: Mapped[str] = mapped_column(String(300))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    address: Mapped[str | None] = mapped_column(String(500))
    category: Mapped[str | None] = mapped_column(String(80))     # as the source gave it
    activity_type: Mapped[str] = mapped_column(String(24), default="tour")  # mapped, editable at filing
    provider: Mapped[str] = mapped_column(String(12), default="other")  # google | apple | other
    source_url: Mapped[str | None] = mapped_column(String(2000))
    notes: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16), default="api")      # ios | web | mcp | api
    # The Places Library (SPEC-11, D-214): what to do there, how much it matters,
    # whether they went, and where it is in words (D-215) for the Atlas.
    todo: Mapped[str | None] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(8), default="someday",
                                          server_default="someday")   # someday | must
    visited_on: Mapped[str | None] = mapped_column(String(10))         # YYYY-MM-DD
    locality: Mapped[str | None] = mapped_column(String(120))
    region: Mapped[str | None] = mapped_column(String(120))
    country_code: Mapped[str | None] = mapped_column(String(2), index=True)
    locality_source: Mapped[str | None] = mapped_column(String(8))     # client | photon | airport
    geohash: Mapped[str | None] = mapped_column(String(9), index=True)  # clusters, D-216
    search_text: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class SavedPlaceFiling(Base):
    """A saved place put on a trip (SPEC-11 D-212): filing no longer consumes the
    place, so each trip it went onto is one row here. All soft links (house rule
    3); deleting the activity or the trip clears the row, and the unique index
    keeps a place off the same trip twice."""
    __tablename__ = "saved_place_filings"
    __table_args__ = (Index("uq_saved_place_filings_place_trip", "place_id", "trip_id",
                            unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    place_id: Mapped[str] = mapped_column(String(36), index=True)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    activity_id: Mapped[str | None] = mapped_column(String(36), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class PlaceList(Base):
    """A person's own list of saved places (SPEC-11 D-213): "Want to go", "Ramen
    to try", or a Google list brought over (`source` google:<name>). Own-only."""
    __tablename__ = "place_lists"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    name: Mapped[str] = mapped_column(String(120))
    emoji: Mapped[str | None] = mapped_column(String(16))
    description: Mapped[str | None] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str | None] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class PlaceListMember(Base):
    """A saved place in a list; many-to-many, soft links (D-213)."""
    __tablename__ = "place_list_members"
    __table_args__ = (Index("uq_place_list_members_list_place", "list_id", "place_id",
                            unique=True),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    list_id: Mapped[str] = mapped_column(String(36), index=True)
    place_id: Mapped[str] = mapped_column(String(36), index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TripExpense(Base):
    """Run·dere 4.8 — an expense or a settle-up payment on a trip (SPEC-10,
    YONDER-172, D-173).

    Follows the trip's sharing (D-174): whoever can view the trip sees it, whoever
    can edit the trip can change it; `owner_id` records who entered it. `payer_id`
    is a TravelerIdentity id on the trip's roster (D-175), so an off-platform guest
    can pay. Amounts are decimal strings in the expense's own `currency`; `rate`
    is units of the trip's expense currency per 1 unit of `currency` (D-176), NULL
    when unknown (then it's left out of the balances). A settlement (D-177) is the
    same row with kind="settlement": the payer paid the one share's traveller.
    Soft links on trip_id and activity_id (house rule 3)."""
    __tablename__ = "trip_expenses"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    kind: Mapped[str] = mapped_column(String(12), default="expense")      # expense | settlement
    title: Mapped[str] = mapped_column(String(200), default="")
    amount: Mapped[str] = mapped_column(String(32))                       # decimal string
    currency: Mapped[str] = mapped_column(String(3))
    rate: Mapped[str | None] = mapped_column(String(32))                  # trip currency per 1 unit
    rate_source: Mapped[str | None] = mapped_column(String(12))           # same | entered | frankfurter | discover
    # D-195: the date the rate is for, and the trip_rates row it came from (soft).
    rate_date: Mapped[str | None] = mapped_column(String(10))
    rate_id: Mapped[str | None] = mapped_column(String(36))
    spent_on: Mapped[str | None] = mapped_column(String(10), index=True)  # ISO date
    payer_id: Mapped[int] = mapped_column(Integer)
    split: Mapped[str] = mapped_column(String(8), default="equal")        # equal | exact
    category: Mapped[str] = mapped_column(String(16), default="other")
    activity_id: Mapped[str | None] = mapped_column(String(36), index=True)
    # D-181: the planned item this actual fulfils (soft link), for plan vs actual.
    budget_item_id: Mapped[str | None] = mapped_column(String(36), index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16), default="api")        # ios | web | mcp | api | capture
    # D-263: the booking it was logged from, and what was logged (hand edits differ).
    source_key: Mapped[str | None] = mapped_column(String(200), index=True)
    source_sig: Mapped[str | None] = mapped_column(String(64))
    # Where the person was when they logged it (YONDER-212). Captured by the iOS
    # app only; web, MCP and agents send none. Same names as JournalEntry.
    place_lat: Mapped[float | None] = mapped_column(Float)
    place_lon: Mapped[float | None] = mapped_column(Float)
    place_label: Mapped[str | None] = mapped_column(String(256))
    place_accuracy_m: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class TripBudgetItem(Base):
    """A PLANNED cost on a trip — the budget (SPEC-10, D-178/D-179). Separate from
    TripExpense on purpose: only actuals feed balances, settle-up and the trip's
    actual cost (D-178). One estimated amount for the travellers tagged on it
    (TripBudgetTraveler, D-184) — never multiplied by people or days; a room
    for two is one cost. Research agents save `draft` rows
    (D-180); the person keeps them (`kept`), and agents never overwrite a kept
    row. Same sharing as expenses (D-174). Soft links (house rule 3)."""
    __tablename__ = "trip_budget_items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    owner_id: Mapped[str | None] = mapped_column(String(36), index=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    category: Mapped[str] = mapped_column(String(16), default="other")
    amount: Mapped[str] = mapped_column(String(32))                       # estimate, decimal string
    currency: Mapped[str] = mapped_column(String(3))
    rate: Mapped[str | None] = mapped_column(String(32))
    rate_source: Mapped[str | None] = mapped_column(String(12))
    rate_date: Mapped[str | None] = mapped_column(String(10))             # D-195, as on TripExpense
    rate_id: Mapped[str | None] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(8), default="kept")        # draft | kept
    # D-184: when it applies for these travellers, if not the whole trip (no multiplying).
    start_date: Mapped[str | None] = mapped_column(String(10))
    end_date: Mapped[str | None] = mapped_column(String(10))
    place_key: Mapped[str | None] = mapped_column(String(128))            # "JP:Tokyo", optional
    activity_id: Mapped[str | None] = mapped_column(String(36), index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    sources: Mapped[list | None] = mapped_column(JsonCol)                 # [{title, url}]
    source: Mapped[str] = mapped_column(String(16), default="api")        # ios | web | mcp | api | capture
    # D-263: when a booking's balance is due; the booking it came from, as on TripExpense.
    due_on: Mapped[str | None] = mapped_column(String(10))
    source_key: Mapped[str | None] = mapped_column(String(200), index=True)
    source_sig: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now)


class TripRate(Base):
    """One exchange rate on a trip's shared, dated rate table (YONDER-237, D-195):
    units of `quote` (the trip's balance currency) per 1 `currency`, for
    `rate_date`. One table for everyone on the trip, so two travellers asking
    about the same day get the same number. `as_of` is the date the feed
    actually published (Frankfurter answers a weekend with Friday's rate).
    Expenses copy the rate they used, so refreshing a row never re-rates them.
    Soft link on trip_id (house rule 3); purged with the trip's expenses."""
    __tablename__ = "trip_rates"
    __table_args__ = (UniqueConstraint("trip_id", "currency", "quote", "rate_date",
                                       name="uq_trip_rate_day"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    currency: Mapped[str] = mapped_column(String(3))
    quote: Mapped[str] = mapped_column(String(3))
    rate_date: Mapped[str] = mapped_column(String(10))
    rate: Mapped[str] = mapped_column(String(32))
    as_of: Mapped[str | None] = mapped_column(String(10))
    source: Mapped[str] = mapped_column(String(12))                       # frankfurter | discover
    fetched_by: Mapped[str | None] = mapped_column(String(36))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TripBudgetTraveler(Base):
    """Who a planned cost is for (D-184): it counts only for these travellers, and
    only they (and whoever entered it) can see it (D-183). Soft link, no DB FK."""
    __tablename__ = "trip_budget_travelers"

    budget_item_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    traveler_id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)


class TripExpenseComment(Base):
    """A comment on an actual expense, so the people on it can talk it through
    (D-185). Visible exactly where the expense is (D-183). Soft links."""
    __tablename__ = "trip_expense_comments"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    expense_id: Mapped[str] = mapped_column(String(36), index=True)
    trip_id: Mapped[str] = mapped_column(String(36), index=True)
    author_id: Mapped[str | None] = mapped_column(String(36), index=True)   # users.id
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class TripExpenseShare(Base):
    """Who an expense is for, and their part of it in the expense's currency
    (SPEC-10, D-175). Always stored explicitly — an equal split too — so a later
    roster change never rewrites a past expense. Soft link, no DB FK."""
    __tablename__ = "trip_expense_shares"

    expense_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    traveler_id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    amount: Mapped[str] = mapped_column(String(32))


class InboxAddress(Base):
    """A user's own email-forward address (SPEC-9 D-162, D-190; YONDER-199): the
    admin's mailbox `local@domain` plus this token, `local+<token>@domain`. The
    token is a capability — mail to it is that user's capture — so it is random,
    one per user, and regenerating it retires the old address."""
    __tablename__ = "inbox_addresses"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)    # users.id
    token: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Document(Base):
    """A captured file — a PDF, .ics or .eml (YONDER-179, SPEC-8 D-153/D-196).

    The bytes live outside the database at `<TX_DOCUMENTS_DIR>/<owner_id>/<sha256>`
    (app/documents.py), deduplicated only within one person's files. Only its
    owner ever sees or downloads it (D-196, like the journal's D-134): travellers
    on a shared trip see what was extracted, never the file. Soft links on
    trip_id and batch_id (house rule 3). `purged_at` marks a file whose bytes the
    retention job removed; the row stays as a record."""
    __tablename__ = "documents"
    __table_args__ = (UniqueConstraint("owner_id", "sha256", name="uq_document_owner_sha"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    owner_id: Mapped[str] = mapped_column(String(36), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    content_type: Mapped[str] = mapped_column(String(64))  # application/pdf | text/calendar | message/rfc822
    size_bytes: Mapped[int] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(255), default="")
    source: Mapped[str] = mapped_column(String(16), default="api")        # web | ios | api
    trip_id: Mapped[str | None] = mapped_column(String(36), index=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), index=True)
    scan_notes: Mapped[str | None] = mapped_column(String(255))           # e.g. "has JavaScript"
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Not removed before this day, whatever its trip says (SPEC-13 §7.4): only an
    # imported archive sets it. NULL = the rule alone (D-196).
    kept_until: Mapped[date | None] = mapped_column(Date)


class NotificationTarget(Base):
    """Where admin alerts go (YONDER-253, SPEC-8 D-197): one Pushover
    application/user pair today; other kinds later (app/notify/). Server-wide,
    managed by admins in Settings → Notifications — not env variables.
    `secret_ct` is the kind's credentials, encrypted at rest with secretbox
    (D-151) and never shown again once saved; `config` holds the rest
    (device, priority). `categories` lists the alert categories it wants
    (empty = all)."""
    __tablename__ = "notification_targets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    kind: Mapped[str] = mapped_column(String(16))                 # pushover
    name: Mapped[str] = mapped_column(String(80), default="")
    secret_ct: Mapped[str | None] = mapped_column(Text)
    secret_hint: Mapped[str | None] = mapped_column(String(8))    # "…ab12" of the user key
    config: Mapped[dict | None] = mapped_column(JsonCol)
    categories: Mapped[list | None] = mapped_column(JsonCol)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_by: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(300))


class AlertState(Base):
    """One watched thing's health (D-197): "inbox", "smtp",
    "integration:<user>:<kind>", … An alert goes out when it starts failing,
    as a daily reminder while it still is, and when it recovers — never per
    failed attempt."""
    __tablename__ = "alert_states"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    category: Mapped[str] = mapped_column(String(24))
    label: Mapped[str] = mapped_column(String(120), default="")
    failing: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    fail_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    alerted: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    detail: Mapped[str | None] = mapped_column(String(300))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InboxMessage(Base):
    """One email the inbox poller handled, kept so the same message is never
    captured twice and the admin can see what was dropped and why (D-190). No
    body, sender or subject: the raw mail of a capture lives in its batch's
    artifact (D-15); a dropped one stays only in the admin's own mailbox."""
    __tablename__ = "inbox_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    # sha256 of Message-ID (or the raw bytes) + the user it was for: the same
    # message forwarded to two people is two captures, never one twice.
    message_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    outcome: Mapped[str] = mapped_column(String(16), index=True)
    detail: Mapped[str | None] = mapped_column(String(200))
    batch_id: Mapped[str | None] = mapped_column(String(36))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now,
                                                  index=True)


class ServerSetting(Base):
    """A server-wide setting an admin changes in the app rather than in the
    environment (D-208). Never a secret: credentials stay in the environment
    (D-190) or encrypted per user (D-151)."""
    __tablename__ = "server_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(200), default="", server_default="")
    updated_by: Mapped[str | None] = mapped_column(String(36))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=_now)


class AiCall(Base):
    """One call to the AI endpoint (SPEC-12 §6, D-228): which feature made it,
    for whom, how long it took and whether it worked. Never the prompt, the
    reply or the error text, which can echo travel emails. Kept 90 days
    (app/retention.py)."""
    __tablename__ = "ai_calls"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    feature: Mapped[str] = mapped_column(String(24), index=True)     # extraction, discover
    function: Mapped[str] = mapped_column(String(64))                # travel_extraction, food, …
    provider: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(120))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now,
                                                 index=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(String(64))           # the class name only
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    out_tokens: Mapped[int | None] = mapped_column(Integer)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)


class Origin(Base):
    """Which row of another server a local row came from (SPEC-14 §6.1, SPEC-13
    §7.4), so a second import adds nothing and a linked trip's refresh updates
    its copy in place. Own-only: one person's import never answers for another's.

    `via` keeps the two uses apart ("import" | "link"): a person can hold both
    a copy they imported and a linked trip of the same original. `server_id` is
    the other server's (D-284), "" for an archive from before 5.3, never NULL,
    which the unique rule would let repeat. `origin_id` is that server's own row
    id, an opaque string here. `local_id` is a soft link (house rule 3) and may
    outlive its row on purpose: it is how an import knows a row was deleted here
    and doesn't bring it back."""
    __tablename__ = "origins"
    __table_args__ = (UniqueConstraint("user_id", "via", "server_id", "kind", "origin_id",
                                       name="uq_origin"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36))
    via: Mapped[str] = mapped_column(String(8))
    server_id: Mapped[str] = mapped_column(String(36), default="", server_default="")
    kind: Mapped[str] = mapped_column(String(24))                    # trip, activity, …
    origin_id: Mapped[str] = mapped_column(String(64))
    # A linked trip's item: the host's name for its present state, which a change
    # to it has to give back (SPEC-14 §9). Opaque here.
    version: Mapped[str | None] = mapped_column(String(32))
    local_id: Mapped[str] = mapped_column(String(36), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Household(Base):
    """A group of people (SPEC-16, D-280). It never owns data and by itself opens
    no trip: it says who is in it and who manages it, nothing more."""
    __tablename__ = "households"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class HouseholdMember(Base):
    """An account in a household. The account is the primary key, so the database
    itself keeps one account in one household (SPEC-16 §3)."""
    __tablename__ = "household_members"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    household_id: Mapped[str] = mapped_column(String(36), index=True)
    role: Mapped[str] = mapped_column(String(16), default="member")     # manager | member
    # D-286: an account a manager made and looks after. Such an account never
    # becomes a manager by succession (§6).
    managed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # SPEC-17 §3.2 (D-287): who made them a manager, themself for who started the
    # household; how sure that is, as `TripLink.made_with`: "step" when that session
    # had passed a proven second step or somebody confirmed it since, "paused" until
    # somebody does, NULL for a password alone; and when. `scope.acting_managers`
    # reads all three.
    manager_by: Mapped[str | None] = mapped_column(String(36))
    made_with: Mapped[str | None] = mapped_column(String(8))
    manager_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The same about being let in: whose invitation it was, and how sure that is.
    # `scope.unsure_members` reads them. Empty for whoever started the household.
    invited_by: Mapped[str | None] = mapped_column(String(36))
    joined_with: Mapped[str | None] = mapped_column(String(8))
    # D-300: they share the trips they make from then on with this household, to view.
    # NULL is off. Here and not on the account, so that it ends with the membership: the
    # next household is another choice. `shares_with`: as `made_with`.
    shares_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    shares_with: Mapped[str | None] = mapped_column(String(8))
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # A manager turned the account off, so a manager may turn it on again. Never set
    # for one an admin closed.
    turned_off: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class AccountMark(Base):
    """What a household's managers did that let somebody into an account they made
    (SPEC-16 §4.1, D-299). It belongs to the account, not to its place in a household: it
    outlives release, closing, leaving and joining another, or those would wash out what
    somebody did with only a manager's password. A row for each account a manager made,
    for as long as the account lives.

    Three times the same four: `_by`, whose name it was done in; `_under`, whoever made
    that manager, when nobody was sure of them, so it is theirs to answer for ("" once
    that account is gone: nobody's); `_with`, how sure it is, as
    `HouseholdMember.made_with`, and "refused" once somebody said it wasn't them; `_at`."""
    __tablename__ = "account_marks"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    made_by: Mapped[str | None] = mapped_column(String(36))
    made_under: Mapped[str | None] = mapped_column(String(36))
    made_with: Mapped[str | None] = mapped_column(String(8))
    made_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The last sign-in link that was used: whoever used it chose the password.
    entered_by: Mapped[str | None] = mapped_column(String(36))
    entered_under: Mapped[str | None] = mapped_column(String(36))
    entered_with: Mapped[str | None] = mapped_column(String(8))
    entered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    released_by: Mapped[str | None] = mapped_column(String(36))
    released_under: Mapped[str | None] = mapped_column(String(36))
    released_with: Mapped[str | None] = mapped_column(String(8))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The sign-in link that waits to be used, by its hash. Apart from the last used one,
    # or making a new one would hide who used that. `link_with` "admin": one an admin or
    # the operator made to open an account again that somebody said wasn't theirs.
    link_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    link_by: Mapped[str | None] = mapped_column(String(36))
    link_with: Mapped[str | None] = mapped_column(String(8))
    link_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    link_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # An address a manager typed. Not the account's until the person says so: nothing is
    # sent to it, and no password reset.
    typed_email: Mapped[str | None] = mapped_column(String(255))
    # What was taken off the account while it waited, for its person to read on Home.
    removed: Mapped[str | None] = mapped_column(String(255))
    # An admin said that whoever signs in by this username at the provider is its person.
    sso_ok: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")


class HouseholdInvite(Base):
    """An invitation to a household (SPEC-16 §6): to the username or email a
    manager typed, or a one-time link (`code_hash`, and no `typed`). `user_id` is
    the account it is for, or NULL; the managers are never told which, as for
    TripShareRequest (app/households.py). One row per manager who asked. `answer`
    is NULL, "accepted" or "declined"."""
    __tablename__ = "household_invites"
    __table_args__ = (UniqueConstraint("household_id", "typed", "created_by",
                                       name="uq_household_invite"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    household_id: Mapped[str] = mapped_column(String(36), index=True)
    created_by: Mapped[str] = mapped_column(String(36), index=True)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    typed: Mapped[str | None] = mapped_column(String(255))
    code_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    # As `HouseholdMember.made_with`, for the session that sent it (SPEC-17 §3.2).
    made_with: Mapped[str | None] = mapped_column(String(8))
    answer: Mapped[str | None] = mapped_column(String(16))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ArchiveExport(Base):
    """One build of a person's Run·dere archive (SPEC-13 §2.5, D-241). A
    durable row, like a DiscoveryRun: the build runs in the background and a
    restart mustn't lose track of it. Own-only: only `user_id` ever sees the
    row or its file, at `<TX_EXPORT_DIR>/<user_id>/<id>.zip`; the id is random.
    Not itself exported, and deleted with the account (app/ownership.py).

    `status`: building | ready | failed | replaced (a newer build took its
    place) | expired (the retention job removed the file after 7 days).
    `error` is an exception's class name only, never its message."""
    __tablename__ = "archive_exports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    status: Mapped[str] = mapped_column(String(12), default="building", index=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    sha256: Mapped[str | None] = mapped_column(String(64))
    format_version: Mapped[int] = mapped_column(Integer, default=1)
    error: Mapped[str | None] = mapped_column(String(64))


class AccountDeletion(Base):
    """A request to delete an account (SPEC-13 §3.3, D-242). One row per
    request; `users.deletion_due_at` is the lock, this is the record.

    `status`: pending | cancelled | done. `requested_by` is who asked: the
    person themself, an admin, or NULL for the operator's command line;
    `by_admin` says which kind, and survives the ids being cleared. `choices`
    holds the person's per-trip answers, `{trip_id: {"action": "hand" |
    "delete", "to": user_id}}`, applied only when the purge runs (§3.4).

    The row outlives the account so the mailbox step can be retried: once the
    purge has run, `user_id` and `choices` are cleared and `mail_ids` holds
    only the Message-IDs still to move to Trash (§3.5). Soft links, no foreign
    keys (house rule 3)."""
    __tablename__ = "account_deletions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    requested_by: Mapped[str | None] = mapped_column(String(36))
    by_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    choices: Mapped[dict | None] = mapped_column(JsonCol)
    mail_ids: Mapped[list | None] = mapped_column(JsonCol)
