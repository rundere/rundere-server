# SPEC-4 Phase 2 — Per-user data isolation & trip sharing

Detailed design for Phase 2 of the Yonder 4.0 line (SPEC-4 Workstream B/Data).
Decisions **D-119–D-121**. Depends on Phase 1 (auth) being complete.

## Goal

Turn Yonder from single-tenant into a **shared household with per-user
isolation**: each person sees their own trips (plus trips shared with them) and
their own captures, while existing data stays open. Expansive but **steadily
migrated** (D-112): mixed null-owner (open) + owned rows must run correctly
forever, with **no backfill**.

**Storage-agnostic.** Entirely Alembic schema + app-layer query scoping — no
filesystem layout or OS permissions. Identical on a Docker named volume or a host
bind mount; the content-addressed Artifacts store stays shared (access gated on
the DB rows that reference a file, never per-file perms).

## Two ownership roots

Isolation has **two anchors**, each with its own `owner_id` and its own entry of
new data:

1. **Trip** — the planning side. A trip is owned by its creator and can be
   **shared** with other users. Trip *substance* (activities, discovery,
   packing, travellers) **inherits** the trip's visibility (no own column).
2. **TravelItem (capture)** — the intake side. A capture is owned by **whoever
   submitted it**, established by the **credential that ingested it** (the
   Apps Script API key or the `/capture/web` proxy identity). The review queue
   is per-submitter.

Everything else (global reference/config tables) is never isolated.

### Trip visibility — Trip is visible to `U` iff any of:
1. `trips.owner_id IS NULL` — legacy/open, shared with everyone
2. `trips.owner_id == U.id`
3. a `trip_members(trip_id, U.id)` row exists — shared with U (**member = full
   access**, D-112; `role` column reserved for future viewer/editor)
4. `U.is_admin`

### Capture visibility — TravelItem is visible to `U` iff any of:
1. `travel_items.owner_id IS NULL` — legacy/open (unscoped key or pre-4.0 data)
2. `travel_items.owner_id == U.id` — U submitted it (via their key / proxy login)
3. `U.is_admin`

(A capture assigned to a shared trip is additionally shown in that trip's
**linked-captures** view via *trip* visibility — but the **review queue** itself
is strictly per-submitter. The two views answer different questions.)

**Auth disabled** (`TX_AUTH_REQUIRED` off) → no `U`; all scoping is a **no-op**,
identical to pre-4.0. Phase 2 is inert on production until auth is enabled there.

## Writes set ownership

- Manual `create_trip` (`app/trips/routes.py:1392`): `owner_id = U.id`.
- Resolver-minted trip (`app/committing.py:1032`, `source="resolver"`):
  `owner_id = NULL` (open) — background pipeline has no user; open is the correct
  default (D-119).
- **Ingest** (`app/ingest.py`): the authenticating `ApiKey` carries a `user_id`;
  the `IngestBatch` records it, and every `TravelItem` created from that batch
  inherits `owner_id = key.user_id`. An **unscoped key** (`user_id NULL`, e.g. a
  legacy/system key) yields open captures.
- **`/capture/web`**: the proxy identity is resolved to a Yonder user (the
  existing `resolve_proxy_user`); that user owns the resulting capture.
- Trip children: no `owner_id`; creating one requires access to the parent trip.

## Schema (migration 0021)

- `trips.owner_id` — `String(36)`, nullable, indexed (→ users.id, soft). NULL = open.
- `travel_items.owner_id` — `String(36)`, nullable, indexed. NULL = open.
- `ingest_batches.user_id` — `String(36)`, nullable (propagates key → items).
- `api_keys.user_id` — `String(36)`, nullable (→ users.id). NULL = unscoped/legacy.
- New `trip_members`: `id` uuid PK, `trip_id` (idx), `user_id` (idx),
  `role` String(16) default `"member"`, `created_at`, unique(`trip_id`,`user_id`).
- **No backfill** — existing trips and captures keep `owner_id NULL` (open).

## Scoping primitives — new `app/scope.py`

One module, reused by the HTMX routes now and the `/api/v1` layer in Phase 3:

- `trip_filter(user)` — SQLAlchemy predicate for `query(Trip)`. `true()` when
  `user is None` (auth off) or `user.is_admin`; else NULL/own/member.
- `visible_trip_ids(session, user) -> set[str] | None` — for scoping child tables
  by `trip_id` (`None` = "all", skips the `IN`).
- `capture_filter(user)` — predicate for `query(TravelItem)`:
  `owner_id IS NULL OR owner_id == uid` (or `true()` for admin/auth-off).
- `can_access_trip(session, user, trip) -> bool`.
- `require_trip(session, user, trip_id) -> Trip` — load + check; **raise 404**
  (not 403) when not visible, so existence never leaks by id-guessing.

## Enforcement map

**Trip lists (apply `trip_filter`):** `app/dashboard.py:78`;
`app/trips/routes.py:125,142`; the review-detail trip picker
`app/review/routes.py:668`.

**Trip detail / action routes (~25 `session.get(Trip, trip_id)` in
`app/trips/routes.py` + discovery/packing sub-views):** replace with
`scope.require_trip(...)`, cleanest as a `Depends(accessible_trip)` reading the
path `trip_id` + `request.state.user`. Child single-row actions
(`session.get(TripActivity, id)` …) assert access to the parent trip.

**Review queue (apply `capture_filter`):** `app/review/routes.py` `_all_views`
(`query(TravelItem)`) and the dashboard's capture counts → per-submitter.

**Ingest stamping:** `app/ingest.py` sets `IngestBatch.user_id` from the key;
the item-creation path (extraction/processing) copies `owner_id` from the batch.

**Current user in routes:** middleware already sets `request.state.user` when
auth is on; add a light `authn.current_user_optional` dependency (returns `None`
when auth off) that routes pass to `scope.*`. No change when auth is off.

## User-scoped ingest keys (the mechanism the owner asked for)

- `ApiKey` gains `user_id`. `app/cli.py create-key <client> --user <username>`
  scopes a key to a user; without `--user` the key is unscoped (legacy/system,
  open captures). Also surfaced on the **Administer → Users** page and the
  ApiKey admin view.
- Each household member runs their **own** Gmail/GCal Apps Script with **their
  own** scoped key → their captures are owned by them and appear only in their
  review queue.
- `/capture/web` (bookmarklet / share) attributes to the logged-in / proxy user.

## Sharing UI

On the **trip detail page** (owner/admin only): "Shared with" — list members,
add a user from the roster, remove; `POST /trips/{id}/share` / `/unshare`.
Ownership reassignment is admin-only. Viewer/editor grades deferred (`role`
reserved).

## Backward compatibility & rollout

- Auth off → every `scope.*` is a no-op; identical to today. Safe to ship to prod
  ahead of enabling auth there.
- Null-owner trips/captures are universally visible (seeded sample trip + all
  existing prod data stay shared until claimed/assigned).
- Admin override everywhere. Migration additive and reversible.

## Test plan

- `trip_filter`/`visible_trip_ids`: owner sees own+null+shared; stranger sees
  only null(open); admin sees all; auth-off sees all.
- `capture_filter`: submitter sees own+null; stranger sees only null; admin all.
- `require_trip` → 404 for a non-visible trip.
- Child scoping: hidden trip's activities/findings/packing invisible; shared
  trip's visible.
- Writes: manual create stamps `owner_id`; resolver mint leaves NULL; ingest with
  a scoped key stamps batch + items; unscoped key leaves NULL.
- Sharing: add/remove member flips visibility; non-owner can't share.
- Regression: auth off leaves all existing trip/review tests unchanged.
- Live (test stack): `owner` scoped key vs `companion` scoped key → each sees
  only their own captures; `owner`'s private trip hidden from `companion` until
  shared.

## Decisions

- **D-124 — Admin sees platform + the traveller roster only; travel is personal.**
  An admin administers the platform and sets up user↔traveller links — nothing
  more. The admin UI (SQLAdmin) surfaces only platform-config tables (rules,
  source rules, packing catalog, bags, phrasebook, regional languages, API keys)
  plus the **de-duplicated traveller roster** (names, for linking — the only
  user-entered item surfaced to an admin). NO personal travel data — trips, trip
  activities, captures/TravelItems, ingest batches, commit attempts, item keys,
  artifacts, packing, discovery — is exposed in any admin UI; it lives in the
  database only (the operator's last-resort access). Generic placeholder guests
  are excluded from the traveller selection. The admin traveller view is trimmed
  to **name + kind** (linking only); a user's own personal traveller attributes
  (nationality, name-on-ticket aliases, AirTrail mapping — since moved to the
  AirTrail connection, D-150/YONDER-322 — notes) move to a
  **user-facing self-editor** at `/trips/settings/travel-profile` ("Travel
  profile") — each user edits their own, never the admin. (owner, 2026-08-28)
  *Amended by D-249: the roster view also shows and edits "Placeholder guest".*
- **D-249 — A trip's guest becomes a user in two steps: promote on Travellers,
  then link on Users.** A companion quick-added on a trip is a placeholder guest
  (D-100). The admin Travellers roster (Manage travellers) is where an admin
  promotes them: it shows and edits **Placeholder guest** (`generic`), a roster
  flag, not a personal attribute, so D-124 still holds. The Users page picker
  keeps excluding placeholder guests, and the Users page never links an account
  to one, by name or by id. It says to promote them on Manage travellers first.
  A typed name that matches a real traveller links that traveller. It never
  mints a duplicate. (owner, 2026-11-21, YONDER-403)
  *Amended by D-250: approving a link request promotes a placeholder guest in the
  same step.*
- **D-250 — A taken name asks, it doesn't refuse: request a link, an admin approves.**
  Amends D-204 (SPEC-8) and D-249. When a new account types a traveller's name that's
  already on the roster (sign-up, the first sign-in question, `/account/traveller`), it
  sees "There's already a <name> on trips here. Is that you?", not an error.
  - **Yes, ask an admin to link me** records the request on the account
    (`users.requested_traveler_id`, migration 0056). The person carries on, unlinked: the
    request gives no access to that traveller's trips (D-204 still holds). One request
    at a time; asking again for the same traveller doesn't alert again.
  - The admins are told by email and on the admin notification targets (category
    `accounts`), with the **username only**, never the traveller's name (D-197). The
    Users page shows "Wants to be linked to <name>" with **Link** and **Dismiss**.
  - **Link** links them in one step. A placeholder guest (D-100) is promoted on the way,
    since the admin approving is the decision D-249 asks for. It's refused while another
    account already is that traveller. **Dismiss** drops the request. Either way the
    person is emailed, and every step is audited. Any other admin link also clears it.
  - **No, that's someone else** goes back to the name field; **Skip for now** carries on
    unlinked. The name stays in the form, never in a URL. (owner, 2026-11-21, YONDER-403)
  - *Amended by D-280 (SPEC-16 §6):* for a person without a login in a household, its
    managers are told and answer instead of an admin, and trips owned outside the
    household wait for their owner. A name alone never matches such a person: the account
    also gives a manager's username, and without it the name counts as free.
  - *Amended by D-286 (SPEC-16 §4.1):* for an account a household's manager made. Its managers
    view the trips it owns, a third way to be a viewer beside a share (D-122) and support access
    (D-211), and can hand over a sign-in link. An admin can do neither for being one.
- **D-270 — A capture is matched and grouped only with its owner's captures
  (proposed 2026-12-22; agreed by merging).** Amends D-13 and D-45, which matched
  across the whole server.
  - **Same booking.** Two people who capture one booking each have their own, on
    their own trip. Sending your own copy twice still collapses to one. If both file
    it to a trip they share, it is still one timeline item (one per trip and booking).
  - **Same journey.** A round trip's legs share the trip its first leg makes, among
    one person's captures. Companions share a trip by being on it: a booking that
    names someone you already travel with adds them (YONDER-340), and their own
    captures then file there.
  - **Names.** A name on a booking matches only people its owner can see (D-265), when
    logging as well as in review.
  - **Logging asks again.** A capture linked to a trip its owner can no longer add to
    isn't logged; they pick another trip in review.
  - A capture with no owner matches only other such captures. With sign-in off,
    everything is one person's, as before.
  - `python -m app.cli check-crossed` lists what older versions may have mixed.
- **D-265 — Travellers belong to someone; each person sees only their own people
  (proposed 2026-12-10, YONDER-428).** Amends D-22 and D-204, which made travellers
  server-wide with unique names. Today every picker offers every traveller on the
  server: review's Who flew (`resolving.load_identities`), the trip's "Add someone
  you've saved…" on the web, and the roster's `available` in the API and MCP. So one
  person sees everyone else's guests. As more people are tracked, most of them guests,
  that's a privacy leak.
  - **Who you see.** Yourself; the Run·dere users you share a trip with; the guests on
    trips you can see; and the guests you created. This applies to every picker:
    review (Who flew, Who is this for, Paid by), the add-traveller lists (web, API,
    MCP), Costs, and the "acting for" list. The accounts in your household count too, to
    pick from and never to match a name against (SPEC-16 §4), and for its managers the people without a
    login in it. Admins see every traveller on the admin
    Travellers page (D-124), but their pickers follow the same rule as everyone else's
    ("open government, not gaping", D-220).
  - **An owner per traveller.** `traveler_identities.owner_id` is a soft link to the
    account that created the traveller (migration 0062).
    - A traveller linked to an account is owned by that account, for as long as it is
      linked (D-294).
    - Existing guests get the owner of the earliest trip whose roster lists them.
    - A guest on no trip keeps a NULL owner, which means admins only (house rule 2).
    - New guests (quick-add, admin, API, MCP) take the creator as owner.
  - **Names are unique per owner, not server-wide.** Two people can each have a guest
    called "Mum". Adding someone by name matches only among the people you can see.
  - **Sign-up still asks "Is that you?" (D-250).** A new account's typed name is
    still compared with every traveller, because D-250 exists so a guest can become a
    user. The person learns only that the name is taken, as today. When more than
    one traveller has that name, the link request goes to an admin, who picks which
    one (D-204: nothing links by itself).
  - **Matching names on flights.** Matching a ticket's passenger names to travellers
    (RULE-10) uses only the travellers the capture's owner can see. That stays
    deterministic. Captures resolved earlier keep their matches; nothing is
    re-resolved.
  - **Apps.** Gated on the capability `traveller_scope`. Lists keep YONDER-428
    part 1's marks and order (`kind`, `has_account`; you, then logins, then guests).
  - Considered and set aside: one owner set per traveller (many owners). Visibility
    through trips already covers sharing, so a single owner only decides who sees a
    guest that's on no trip.
- **D-294 — What a person entered about themself stays theirs when their login is
  unlinked (owner, 2026-12-23; 5.3).** It extends what D-289 says of the discovery profile
  to homes, travel details (nationality, base currency, time zone, notes, other names,
  AirTrail id) and the packing profile.
  - **Only that account sees or uses them.** For everyone else, an admin, a household
    manager or another account linked there, the pages, the API, runs, the household copy and
    the archive hold nothing of it. The trip page stops showing the nationality. While
    the login is linked, the others who can edit a trip still see it, as before (D-199).
  - **The pages say so first,** before the form, and whether or not anything was
    saved. The packing profile in the API has `notice`, as the discovery profile has.
  - **Each page is its own.** Saving one deletes what the account kept there and nothing
    else; the other three stay hidden. Adding one home replaces all their homes. A save
    that is refused deletes nothing.
  - **The same account finds it again** when it is linked again, except what someone saved
    over. What a caretaker entered before a login was linked is that account's
    from then on (D-250), so the same rule holds for it.
  - **The name stays visible. Other names** (`aliases`) and the AirTrail id are still
    used to match a booking or a flight to the traveller, and shown to nobody.
  - **Whose the traveller is.** Linking makes the account its owner, "Name (2)" when it has
    someone by that name. Unlinking leaves it with no owner, so the admins look after it:
    it doesn't go back to whoever made it, as nothing records who that was.
  - **Deleting an account deletes only its own:** the parts marked as its, on any
    traveller, and on the one it is linked to or made also the parts marked as nobody's.
    A part marked as another account's stays, and so does the traveller while one is left,
    also when the account deleted is the one linked there now. Its owner is then nobody,
    the admins. The traveller goes too when nothing is left on it, no account is linked, it
    has no owner and no trip lists it. Preferences that stay don't start to count because
    the deleted account had said yes.
  - **One made by an account that is deleted, and linked to another,** passes to the linked
    account, never to a trip's owner. Deleting the traveller itself deletes all of it.
  - **At the same moment.** A deletion and a link to the same traveller come one after the
    other: the link finds the traveller as the deletion left it, or is refused. A person's
    own save that arrives after their login was unlinked is refused with "nothing was
    saved" (404 in the API); it never lands as whoever looks after the traveller's.
    Whoever holds more than one traveller takes them all at once, by id, after any
    household. A page or answer that saves nothing lets go of the person first or
    at once after. Form routes run in a worker thread (`app/forms.py`).
  - **The archive holds what is still theirs.** An account with no traveller now gets the
    parts marked as its own; one linked to another traveller gets that one's only
    (SPEC-13 §2).
  - **Homes that name nobody,** from before 4.1, belong to the server's own (`self`)
    traveller: 0075 gives them to it, with the packing and discovery profile that name
    nobody if it has none. Without a `self` traveller they stay the server's. A home saved
    since, before there was a `self`, is read, given to it on an unlink and deleted as its.
  - **A packing or discovery profile that names nobody** is shown to no one while people
    sign in, as nothing says whose it is: not to the next `self` either. With sign-in off
    it is still the server's one person's, and becomes the first account's when that is made
    for a `self` traveller.
  - **Captures without an owner have no home** once the `self` traveller's login is
    unlinked, until it is linked again or someone saves homes there (accepted; for the
    release notes).
  - **Preferences on a trip are as D-289 has them:** where the person had said yes they
    still count, combined and unnamed, after the login is unlinked.
  - **On the upgrade** everything on a linked traveller becomes that account's, and the
    account its owner. Nothing recorded whose the data was for logins unlinked earlier, so
    it stays as it is and whoever looks after the traveller still sees it. Two accounts
    that already share a traveller both keep seeing everything.
  - **With sign-in off** there is one person, who sees everything; what they save changes
    nothing about whose it is, for all four pages.
  - **Where:** `traveler_identities.details_user_id`, `homes_user_id` and
    `packing_user_id` beside `profile_user_id` (migration 0075). `app/trips/who.py` has the
    one rule, `profile_hidden`.

## Decisions (D-119–D-121)

- **D-119 — Resolver-minted trips are open (NULL owner).** The commit-stage mint
  has no user context; NULL keeps it visible to all, consistent with
  open-by-default (D-112). (owner, 2026-08-27)
- **D-120 — Captures are per-submitter, owned via the ingesting credential.**
  Rather than a shared review queue, each capture's owner is the user behind the
  API key (or `/capture/web` proxy identity) that submitted it; the review queue
  is per-submitter (+ open + admin). Household members each run their own
  user-scoped Apps Script key. (owner, 2026-08-27)
- **D-123 — Packing is PER-USER within a trip; Discovery stays joint.** A packing
  plan/items are generated for and tied to the *viewing user* (keyed by
  trip_id + user_id) with no cross-visibility — a companion never sees my socks &
  underwear. Only editors (travellers/owner/admin) generate packing, and each
  sees only their own. Existing plans (user_id NULL) stay legacy/shared until
  regenerated (steady migration). Discovery findings remain trip-level shared.
  The **PackingProfile is per-traveller** (its `traveler_id` — the D-82 hook):
  generation loads the viewing user's own profile via their traveller, and the
  Administer → Packing profile page edits *your own* profile (admin-managing
  another traveller's profile is a later enhancement). (owner, 2026-08-28)
- **D-122 — Trip access is two-tier: travellers (who are users) get implicit FULL
  access; explicit shares are VIEW-ONLY.** A trip's TripTraveler roster drives
  access — a traveller tied to a user sees & edits the trip automatically (add
  them as a traveller = share it in). A separate TripMember share grants a
  NON-traveller read-only visibility. Enforced by HTTP method inside
  `scope.trip_or_none` (reads need view, writes need edit), so no per-route
  churn. No public/anonymous visibility — access is always a Yonder user.
  (owner, 2026-08-28)
- **D-121 — Trip sharing v1 = "member = full access"; owner_id on trips +
  travel_items only.** A shared user gets full view+edit; the `role` column
  reserves viewer/editor for later. Ownership columns live on the two roots
  (trips, travel_items); trip substance inherits from its trip. (owner, 2026-08-27)
