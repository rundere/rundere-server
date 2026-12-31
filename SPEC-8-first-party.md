# SPEC (planning) — Rundere First-Party: optional integrations, per-user connections, storage posture

**Status: BUILDING (2026-10-12).** D-146–D-152 are **built** (4.8: YONDER-190,
YONDER-192), with the choices in D-186; D-149's stopgap and D-156 are superseded by
them. D-153–D-155 remain proposed; D-196 (owner, 2026-10-13) settles D-153's
storage, limits, retention and scanning for YONDER-179. Tracked in Plane: YONDER-190 (first-party core + airport data),
YONDER-191 (urgent: cross-user integration writes), YONDER-192 (per-user
connections + secrets), YONDER-189 (journal photo references), YONDER-172
(expenses), YONDER-179 (document capture). **Gate for making the repo public**
(YONDER-59): D-149, D-151 and D-152 must ship first.

Rundere started as an extract→resolve→commit pipeline feeding AirTrail and
AdventureLog. It now has its own trips, timeline, journal, packing and users, and
people without AirTrail or AdventureLog accounts capture into it. This spec makes
Rundere the **primary system**. AirTrail and AdventureLog become **optional
extras** that each user connects for themselves, and it states what Rundere will
and will not store.

## Principle: the core works on Rundere's own data (D-146)

- **Core:** trips, captures (the raw capture lives in `ingest_batches.payload`),
  the timeline, the journal text, the traveller roster, packing, hand-entered
  expenses, and photo *references*. All of it works with no external service
  configured.
- **Extras:** AirTrail and AdventureLog sync, Immich/Apple photo resolution,
  currency rates (Frankfurter), geocoding (Photon, with a commercial fallback
  possible), LLM discovery, map tiles and routing. Each one is optional. When one
  is missing or down, pages still render and the feature is simply absent.
- **Every external lookup leaves Rundere-owned data behind.** Cache the result
  (as currency snapshots already are in `DiscoveryFinding.data`) and don't
  re-fetch it on every page view.

## 1. What breaks today without AirTrail / AdventureLog (code read, 2026-09-28)

**AirTrail is Rundere's only airport data.**
- `AirTrailClient.airport_reference()` (`adapters/targets/airtrail.py:95`)
  harvests only airports the user has already flown.
- `airtrail_db_url` reads AirTrail's Postgres (read-only, D-50) for the full
  table.
- Both feed `_airport_resolver()` (`app/trips/routes.py:434`) and
  `resolve_pending()` (`app/resolving.py:880`).
- Without them:
  - airport places get no time zone (`resolve/targets.py:65`) unless the source
    document carries one, so flight times lose their zones;
  - the home-radius check (RULE-28b) lacks country and coordinates, so more items
    go to review;
  - map and Discover locations fall back to a fuzzy Photon search for
    "`<code>` airport".

**AdventureLog shapes trip matching and the write set.**
- `resolve_pending` matches captures against AdventureLog collections. Without
  AdventureLog the list is empty.
- `compute_targets` (`resolve/targets.py:13`) builds the write set in AdventureLog
  and AirTrail terms. `yonder.activity` is only added when a Rundere trip is
  already set (`app/resolving.py:667`). A lodging or event with no Rundere trip
  ends up with no targets and waits in review.
- `country_names()` comes from AdventureLog (it falls back to ISO codes).

**Credentials are server-wide.**
- There is one `TX_ADVENTURELOG_API_KEY` and one `TX_AIRTRAIL_TOKEN`
  (`app/config.py:38-51`), both the owner's.
- They're used for every user's captures (`app/review/routes.py:698`, `:861`;
  `app/review/home.py:47`; `app/cli.py:324-365`).
- "Who is me" is also server-wide: exactly one `TravelerIdentity.kind="self"`, and
  `self_user_id()` (`app/committing.py:158`) returns it.

## 2. Rundere's own airport data (D-147)

- Ship an airport reference table (IATA, ICAO, name, municipality, country,
  lat/lon, IANA time zone), built from a public dataset (OurAirports, or
  mwgg/Airports, which includes time zones). Seed it with a migration or data
  file, and refresh it each release.
- Where a row has no time zone, derive it offline from lat/lon with
  `timezonefinder`, which is already a dependency.
- Airport lookups use this table first. The AirTrail harvest can fill gaps only
  when the user has an AirTrail connection. `airtrail_db_url` is **retired**.

## 3. Rundere-first write set (D-148)

- `yonder.activity` is the **primary** target whenever a Rundere trip exists or
  will be created.
- `airtrail.*` and `adventurelog.*` targets are added **only** when the
  *capture owner* has an enabled connection of that kind (§5).
- Trip matching runs against **Rundere trips**. AdventureLog collection matching
  runs only for users with an AdventureLog connection, and only against that
  user's own collections.
- Country display names come from CLDR/Babel, not AdventureLog.
- **Test:** with nothing configured, a flight capture resolves its airports with
  time zones, attaches to a Rundere trip, is approved and appears on the timeline.

## 4. External writes are owner-scoped (D-149) — urgent stopgap

Until §5 ships, `airtrail.*` and `adventurelog.*` targets are only added for
captures owned by the user the server-wide credentials belong to (the user
linked to the `self` identity). Everyone else gets `yonder.activity` only.

- **Test:** with both integrations configured, a non-owner's capture makes no
  AirTrail or AdventureLog calls.
- **Audit:** list existing external records written from non-owner captures
  (YONDER-191).

## 5. Per-user connections (D-150)

- **No admin tokens.** Once §2 ships there's no reason to have one. Each
  connection belongs to **one user**: their own base URL and their own token,
  limited to what that remote user can do. Two users can connect to the same
  instance with different tokens, or to different instances anywhere on the
  internet.
- **Table `user_integrations`:**
  - `id`, `user_id`, `kind` (`airtrail` or `adventurelog`);
  - `base_url`, `public_url`;
  - `credential_ct` (encrypted, §6), `credential_hint` (last 4 characters);
  - `remote_user_id`, `enabled`;
  - `last_check_at`, `last_check_ok`, `last_error`;
  - timestamps.
- **UI:** Profile → Advanced → Connections, with add, test, disable and delete.
  The health check runs with the user's own token. An admin can see which users
  have which connections and their status, **never** the credentials.
- **"Self" is per user.** RULE-10 (a guest-only flight never goes to AirTrail)
  uses the capturing user's own `User.traveler_id` identity, not the single
  `kind="self"` row. `airtrail_user_id` is read from that user's AirTrail
  connection (blank: the token's own user). The Travel profile's old field is
  gone and is no longer a fallback; the stored value only seeds the connection
  once, on upgrade (YONDER-322, 2026-10-23).
- **Migration:** seed the owner's connections from the existing `TX_*` env vars
  on first boot, and log a deprecation warning plus a notice on the admin page.
  Then remove the variables from `portainer-stack*.yml` and the docs.

## 6. Secrets at rest (D-151)

- **Key:** `TX_SECRETS_KEY` (32 random bytes) or `TX_SECRETS_KEY_FILE` (Docker
  secret), separate from `jwt_secret`. With no key, connections can't be enabled.
  There's **no** temporary per-process key, because stored credentials would be
  unreadable after a restart.
- **Cipher:** AES-256-GCM (`cryptography`, a new dependency), with a fresh
  random nonce for each value. The associated data is
  `integration_id|user_id|kind`, which ties each ciphertext to its row. Each value
  starts with a key-version prefix.
- **Rotation:** `TX_SECRETS_KEYS=v2:…,v1:…`. New values are encrypted with the
  first key, and any listed key can decrypt. `rundere secrets rotate`
  re-encrypts every row with the newest key; then retire the old key.
- **Write-only:** a saved credential is never returned by the UI, the API or
  MCP. The UI shows "saved · ends in …1234 · last OK <time>", with replace or
  delete only.
- **Handling:** decrypt only at the moment of the outgoing call. Never write a
  credential to logs, exception text or `commit_attempts`, which store the
  request payload and the response, never request headers. A test pins that.
- **Lifecycle:** deleting a connection, deleting a user, or the user purge
  removes the ciphertext. Advise users to create a dedicated, revocable
  "Rundere" API key in AirTrail or AdventureLog.
- **Backups:** back up the key separately from the database. If the key is lost,
  users re-enter their tokens.
- **Limit:** this protects database dumps and backups. It doesn't stop someone
  who holds both the running server and the key. That is the same stance as
  `share_with_admins`: in-app policy, not zero-knowledge.

## 7. Outbound URL safety (D-152)

User-supplied base URLs are fetched by the server, which is a server-side
request forgery (SSRF) risk.

- Require `https`.
- Resolve the host and reject loopback, private (RFC 1918 / ULA), link-local,
  CGNAT and metadata addresses. Check again **at connect time**, not only when the
  connection is saved (DNS rebinding).
- Don't follow redirects to blocked addresses.
- Set connect and read timeouts and a cap on response size.
- **Admin allowlist:** an admin-managed list permits specific LAN hosts, e.g. the
  home AirTrail at `http://airtrail:3000`.
- User-facing errors show a status code and a short reason, never the raw
  response body.

## 8. Storage posture (D-153, D-154, D-155, D-196)

- **D-153: Rundere stores documents, per user.** It stores files tied to the
  capture surface (PDF, .ics, .eml; YONDER-179). It never stores photos, audio or
  receipt images.
  - A new `documents` store: `owner_id` (not null), sha256, content type, size,
    source, and optionally a trip.
  - Bytes live at `documents/<owner_id>/<sha256>`, deduplicated only within one
    user.
  - Deleting a user or trip removes their files directly, with no counting of
    references across users. Per-user storage quotas.
  - The current `artifacts` table is one global index with no owner (and no
    bytes are actually written to disk). Leave it as capture provenance; don't
    extend it.
- **D-154: journal photos are references, not files** (this supersedes the
  SPEC-6 §1 plan for `Artifact` media).
  - An entry records photo references: the service, the reference, when and where
    the photo was taken, a checksum, and whether it's pinned.
  - On iOS, the capture date and location read from the shared file are kept, and
    the file itself is discarded.
  - "This note's photos" is a lookup by capture time (and place) in the user's
    own library: PhotoKit on iOS, the Immich API, and manual links for Google
    Photos.
  - Photos are verified once, at **trip close-out**, in a photo section of the
    post-trip review shell (SPEC-5 D-130). Kept photos are then frozen as real
    IDs, and an album can optionally be created in the user's own photo service.
  - Receipts are ordinary photo references. Details: YONDER-189.
- **D-155: no transaction imports, no receipt OCR.** No bank or card feeds, CSV
  or statement imports, aggregators, or vision-based extraction. Expenses
  (YONDER-172) are entered by hand or pre-filled from prices in booking captures.
  Rundere isn't a corporate expense system.
- **D-196: the documents store's limits, retention and safety (YONDER-179;
  owner, 2026-10-13).** This makes D-153 concrete. Sizing from production on
  2026-10-13: 32 captures since 2026-08-04 total about 3.3 MB, and booking PDFs
  are usually 0.1–2 MB, so a heavy traveller stores roughly 150 MB a year.
  - **Where:** a local folder named by `TX_DOCUMENTS_DIR`, set by the hoster.
    Empty means file capture is off, and everything else works as before. The
    README leaves the location open: any local disk works. A network share
    works too, but a hard-mounted NFS share hangs uploads while the NAS is
    away, so a local folder backed up to the NAS is the recommended setup. The
    owner's deployment uses a folder on a local data disk. Bytes live
    at `<dir>/<owner_id>/<sha256>`, as in D-153.
  - **What:** PDF, .ics and .eml only. The type is decided from the file's
    content, never its name. Nothing else is stored; D-153's "no photos, audio
    or receipt images" stands.
  - **Limits:** at most **25 MB per file** and **1 GB per user**. The default is
    `TX_DOCUMENT_QUOTA_MB=1024`, and an admin can raise it for one user. Usage
    counts each of that user's distinct files once. At the limit, new files are
    refused with a clear message saying how much is used. Nothing is ever
    deleted to make room.
  - **Retention:** a file is kept for the life of its trip, and its stored copy
    is deleted **12 months after the trip ends** (its end date, else its start
    date). What was extracted from the file stays: the capture, the timeline
    items and the review record. A file filed to no trip is deleted 12 months
    after it was uploaded. Deleting a trip or an account deletes its files at
    once, as in D-153. A daily job does the purge and logs counts only. Each
    file shows the date it will be removed. A file that an imported archive holds
    stays at least 30 days from the import (SPEC-13 §7.4).
  - **Safety:** every file goes through YONDER-243's scanner before it is
    stored or parsed:
    - ClamAV (`TX_CLAMAV_URL`) must be configured, or file capture stays off.
      If the scanner is unreachable, the upload is refused rather than stored
      unscanned. Infected files are refused.
    - PDFs get the static checks. Launch, ImportData and GoToE actions, XFA,
      rich media, encryption, malformed files, and anything over 25 MB or 200
      pages are refused. JavaScript and embedded files are noted.
    - An .eml's attachments are checked the same way. Only its PDF and .ics
      attachments are ever parsed.
  - **Who sees a file:** only the person who uploaded it, as with the journal
    (D-134). Travellers on a shared trip see what was extracted from it, never
    the file itself.
  - **Serving a file back:** download only, with `Content-Disposition:
    attachment` and `X-Content-Type-Options: nosniff`. A file is never shown
    inside a Rundere page, so a PDF's scripts can never run in the app.
  - **Raw captures follow the same 12 months (amends D-15; owner,
    2026-10-13):** *"It needs to be archived and deleted after a while."*
    - D-15's "kept" now means kept for the life of the trip plus 12 months,
      not forever.
    - After that, a capture's raw payload is deleted: the whole email
      (`raw_message_base64`) with its attachments, and a web capture's HTML.
    - The row stays as a tombstone: its sha256 content address, when it
      arrived, its owner, and the subject and sender. Everything extracted
      from it stays: the capture, the timeline items and the review record.
    - Re-processing a purged capture is no longer possible, and the review
      screen says so.
    - A capture filed to no trip is purged 12 months after it arrived.
      Captures still waiting in review are never purged.
  - **The mailbox copies (owner, 2026-10-13).** The inbox poller files each
    handled email into `Rundere/Captured` or `Rundere/Dropped` in the hoster's
    mailbox. Rundere clears only those two folders, never anything else in the
    mailbox:
    - **Captured:** moved to Trash on the same day Rundere deletes its own copy,
      12 months after the trip ends (or after arrival, when the capture has no
      trip). The message is found again by its Message-ID, which the capture's
      tombstone keeps. A failed mailbox step is retried the next day.
    - **Dropped** (unknown address, too large or rate-limited, so never
      captured): moved to Trash after **30 days**. That's long enough to notice
      a misdirected booking and forward it again.
    - **Deletion moves mail to Trash** (`TX_INBOX_TRASH_FOLDER`, default
      `Trash`), so it can be recovered until the mail provider empties the
      Trash. Rundere never expunges mail permanently.
    - The daily retention job does this when the inbox is configured, and logs
      counts only.
  - **Settings for other hosters:** `TX_RETENTION_MONTHS` (default 12) and
    `TX_INBOX_DROPPED_DAYS` (default 30).

## 9. Admin notifications (D-197)

- **D-197: Admins are alerted when a service fails (YONDER-253; owner,
  2026-10-13).** *"Notification as a function, and the first target supported
  is Pushover … managed in App … so over time we add more Notification
  targets."*
  - **Targets** are rows (`notification_targets`) that admins manage in
    Settings → Notifications, not env variables. Each has a kind (`pushover`
    first; others plug into `app/notify/`), a name, the alert categories it
    wants (mail, integrations, storage, jobs, ai, research; none = all) and an on/off
    switch. Its credentials are encrypted at rest with secretbox (D-151, bound
    to the row) and never shown again: Pushover's user key shows as "…ab12".
    Each target has a "Send test" button and shows its last error.
  - **What's watched** (`alert_states`, one row per thing):
    - the email inbox (IMAP), reported by the reader on every read, plus a
      check for a reader that has silently stopped;
    - outgoing mail (SMTP), reported on every send and on an hourly sign-in
      check that sends nothing;
    - each enabled AirTrail and AdventureLog connection, checked hourly and
      named by its owner's username;
    - the documents store folder (missing, unwritable, or lost its marker);
    - the ClamAV scanner;
    - the daily retention sweep;
    - the LLM (Ollama);
    - the trip-research sources — **SearXNG, Open-Meteo and Frankfurter**
      (owner, 2026-10-13: *"I am very worried that searxng is unreliable"*).
      Each is probed hourly with a real request; SearXNG's counts as failing
      when it answers with *no results*, its usual quiet failure, and the
      alert names the search engines that didn't answer. Hourly, because
      SearXNG's upstream engines throttle frequent automated queries. Every
      real call is also counted (`discover/health.py`), the Notifications page
      shows each source's failure rate since the server started, and a
      Discovery run in which a source failed half or more of at least 3 calls
      alerts on its own, then sends "recovered" after a healthy run.
    Anything not configured isn't watched. A background monitor runs every
    15 minutes, and the admin page has "Check now".
  - **When:** an alert goes out when something starts failing (after 2 failures
    in a row for the inbox, connections, scanner and LLM, so one dropped
    connection pages nobody; after 1 for mail, the store and the sweep), once
    every 24 hours while it still is, and once when it recovers (sent quietly).
    Never per failed attempt.
  - **Content:** the service's name, a short reason and at most a username.
    Never a credential (mail and IMAP errors are already redacted), an email
    address or anyone's content. The Pushover endpoint is fixed, so no URL is
    taken from anyone (D-152). Sending happens off the caller's thread, so an
    alert never slows or breaks the thing that failed.

## 10. Who someone is on a trip (D-199)

- **D-199: Four tiers on a trip, and the API says which one you are (YONDER-185,
  which absorbs YONDER-182; owner, 2026-10-14).** Being *on* a trip (the roster,
  `TripTraveler`) and being able to *open* it (access) are separate questions:
  1. **You**: the owner, who works the trip.
  2. **A companion with an account**: on the roster and linked to a login
     (`User.traveler_id`). Full access, as D-122 already gives travellers.
  3. **A guest companion**: on the roster with no login, tracked for planning.
  4. **A viewer**: has a login and an explicit share (`TripMember`) but isn't
     travelling. **View-only**, which D-122 already enforces in `app/scope.py`.
  - *Demo is not a tier.* The demo server is a read-only server mode (YONDER-181,
    D-198), not a kind of person.
  - *No editor share yet.* Editing still comes with travelling (D-122). A
    non-travelling editor would need its own decision.
  - **`my_role`** on every `TripSummary` (and so every snapshot and MCP
    `get_trip`): `owner` | `traveller` | `admin` (editing through admin sharing,
    4.1) | `viewer`, from `scope.trip_role`. It is `viewer` exactly when
    `can_edit` is false; `can_edit` stays for older app builds. The demo server
    reports `viewer` on every trip.
  - **`has_account`** on each traveller in a snapshot: true when a login is
    linked to that roster person.
  - **What a viewer sees: the timeline and the map, nothing personal** (owner,
    2026-10-14: a viewer is *"invited to see the trip and not participate"*;
    they *"just focus on timeline and map"*). That's the timeline, the places
    and map, the trip PDF and travellers' names, each marked "Has login" or
    "Guest · no login". **No** Discover (they can't run it and needn't care
    about things to do), packing (*"that is personal"*, D-123), costs (D-183
    already shows them none), journals (D-134), linked captures, or travellers'
    profile details such as nationality, which editors do see until the person's login is
    unlinked (D-294). Viewers can't start Discovery runs;
    the API now refuses them, as the web always did.
  - **API:** a viewer's snapshot carries only `trip`, `activities`,
    `travelers` and `places`. Discover, the discovery profile, packing,
    captures and rates are left out.
  - **Web:** a "View only" badge in the trip header. No Edit, Delete, Add,
    Remove or Run controls. Only the Travellers and Timeline tabs (plus
    Sharing). The Sharing tab splits people into
    "Can edit (travellers with a login)" and "Can view", in words and icons,
    not colour alone. The server still refuses viewers' writes
    (`scope.trip_or_none`, `require_trip(edit=True)`); hiding only stops
    offering them.
  - **MCP:** the instructions tell agents that `viewer` means read-only. Every
    write tool calls an edit-guarded `/api/v1` function, so writes are refused.
  - Turning a guest into an account holder is a separate item with its own spec
    (YONDER-260: invite links and templates).

## 11. The demo server (D-198)

- **D-198: A read-only demo server with one shared login (YONDER-181; owner,
  2026-10-14).** It exists for App Review, external TestFlight and anyone
  curious: *"They are there to view pre-seeded data, they cannot create new
  records."* This replaces the 2026-09-27 plan for a writable demo.
  - **One switch, one login.** `TX_DEMO_MODE=true` with `TX_DEMO_USERNAME`
    (default `demo`) and `TX_DEMO_PASSWORD`. The password isn't a secret: the
    sign-in page shows it and the app's "Try the demo" fills it in. There's no
    separate reviewer account and no database column; the demo user is
    whoever `TX_DEMO_USERNAME` names, created at startup, never an admin.
  - **Every write is refused**, except signing in and out (`demo_guard`, the
    outermost middleware). The API gets a 403 (`{"detail": …, "demo": true}`).
    An HTMX action shows the message in the demo banner. `scope.can_edit_trip`
    answers false, so every edit check follows from it.
  - **Everything is visible.** The demo user owns the seeded trips, so
    `my_role` is `owner` with `can_edit: false`. Edit controls hide on
    `can_edit`, and tabs trim only for D-199's viewer. The server decides what
    can be edited; demo isn't a user type.
  - **Closed (404):** MCP, OAuth and its discovery documents, OIDC,
    registration, password reset, ingest, admin and Users, Connections, Server
    mail, Notifications, personal API tokens and connected apps.
    `/api/v1/auth/methods` reports `password: true`, no OAuth or SSO, and
    `demo: true`.
  - **Nothing reaches the outside world.** The inbox poller, retention sweep
    and health monitor don't start. The self-hosted services (Ollama, Photon,
    SearXNG, ClamAV, AdventureLog, AirTrail, Valhalla) are blanked at startup.
    Weather, rates, routes and places are stored in the seed. The only outbound
    traffic is OpenStreetMap tiles for the PDF maps (allowed by the demo's
    firewall).
  - **No request log (YONDER-277, owner 2026-10-15).** A demo server turns off
    uvicorn's access log, whose lines carry the visitor's IP. Traffic is counted
    in aggregate only, by country and region: the proxy pipeline strips the IP
    before anything is stored for analytics. The runbook (§8) and the
    rundere.app privacy page describe the same thing.
  - **It refuses to start** without sign-in, without the demo login, with mail
    (SMTP or IMAP) or SSO configured, or on a database holding any user other
    than the demo user. A real server can never be flipped into demo mode by
    accident.
  - **The sample data** (`app/demo_seed.py`) shows off the home profile and
    travel discovery (owner, 2026-10-14). The demo user's traveller is **Jane
    Doe**, British, based within 10 km of central London, flying from
    **Heathrow**, with Sam as a guest companion with no login. She has three
    trips:
    - **Lisbon & Porto**, under way (day 2 of 5): British Airways out of
      Heathrow, home on Ryanair into Stansted. Ryanair doesn't serve Heathrow;
      Stansted is in London's metro group, so it's still home.
    - **A Paris to Nice road trip** three weeks out, with BA flights either side.
    - **New York** two months ago, on BA.
    They come with Discover, a packing plan, costs (GBP) and a budget, journal
    entries, and two captures waiting in Review. Her home profile keeps London
    out of Discover.
    - Bookings use sample names and `DEMO-` confirmation codes. Airlines are
      real; Discover recommends real, long-standing places.
    - Everything is written through the app's own paths inside
      `demo.seeding()`, the one narrow lift of the read-only rule.
    - Places come from the seed's own table (`SeedGeocoder`, also used by demo
      reads). Weather and rates come from a built-in offline stand-in for
      Open-Meteo and Frankfurter: fixed rates and rough climate averages,
      illustrative only.
  - **Shipped in the image, not fetched.** The seed is code in every release, so
    it always matches the schema it writes. It's never pulled from GitHub at
    run time, which would add an outbound dependency and a supply-chain risk.
    It only runs on a demo server: the startup path and the CLI both check
    `TX_DEMO_MODE`. Changing the data is a PR. A demo upgrade then runs
    `demo-seed --replace` once.
  - **Kept current, never wiped.** Nothing changes, so there is nothing to
    reset. A nightly job (03:00 in `TX_DEMO_TIMEZONE`, default
    Europe/London, and at startup) measures how far the in-progress trip has
    drifted and shifts every seeded date by that many days. It refreshes the
    weather and currency findings and rebuilds the waiting captures; running
    it twice changes nothing. A re-seed (`demo-seed --replace`) runs only when a
    release changes the seed. Managed from the command line only
    (`demo-seed`, `demo-roll`, which refuse to run outside a demo server);
    there's no demo admin. A refused write in the browser shows as a toast.
  - **Hosting** (YONDER-126): its own stack on the home server, behind the
    public ingress, firewalled from the LAN, with SQLite on a volume.
    `demo.rundere.app` is a CNAME to the home server's dynamic-DNS name.

## 12. A trip item may have no date yet (D-210)

Run·dere is for planning as well as for what's booked. A plan often has a place,
a route or an idea before it has a date: "drive the coast road one afternoon",
"the outlet mall on the way back". Run·dere's own trips already hold such items.
A manual activity can be saved without a date and shows under **Date not set**
on the timeline, and a saved place can be filed undated. The capture pipeline
couldn't. Its item schema required a date on every movement, and RULE-31 refused
a directions link without one, so a shared route was lost (YONDER-317). That
rule came from the AdventureLog-first design (SPEC-4, D-90), when a captured
route was written straight into an AdventureLog collection that needed dates.
Since D-146 that no longer holds.

- **"No date yet" is valid everywhere:** every activity type, however it arrives
  (typed in, captured, from Discover or a saved place, the app, the API or MCP).
- **It is explicit, never synthesised.** The item schema's `DateTimeLocal` gains
  `precision: "none"` with no `local` value. D-06 still holds: an unknown time is
  never written as midnight, and now an unknown date is never written as a date
  either.
- **RULE-31 is superseded.** An undated directions capture is extracted like any
  other, into a ground-transport item with its stops and route. It waits in the
  Inbox with the reason "no travel date yet" (`missing_travel_date`). That
  reason is a prompt, not a block: the person can add the date there with the
  usual editor, or approve it onto a trip as it is and date it later. RULE-34
  still holds: a date comes from the person, never from the URL.
- **Only a date-bound write needs a date, and only when it happens.** Run·dere's
  own timeline takes an undated item (the **Date not set** group). An AirTrail
  flight or an AdventureLog visit is skipped with "no date yet" when the commit
  runs, and is written by a later commit once a date is set. Nothing is refused
  at capture.
- **Trip matching** has no date to go on, so the person's trip choice decides
  (D-05). Without one, the Inbox asks.
- **Identity:** an undated item's canonical key can't use a date. It uses what
  identifies it: the route's stops for a ground trip, the place for a stay or
  visit, plus the capture it came from. A later dated capture of the same route
  is a new item, never a silent merge.
- *Found while building it (2026-10-23):* RULE-32 (D-05) asked every directions
  capture for an AdventureLog collection, so a route filed to a Run·dere trip,
  dated or not, could never be approved without AdventureLog. In line with
  D-146/D-192 (AdventureLog optional and second), it now applies only to a route
  that is actually going to AdventureLog.
- **Not part of this decision:** how undated items are shown and managed on a
  trip beyond today's **Date not set** group (YONDER-207, and scheduling hints in
  YONDER-208). That comes in a later release.
- *Amended by D-252 (5.1, §16): an item with no date is a proposed,
  unscheduled item, and **Date not set** becomes **Unscheduled**.*

## 13. The trip PDF: sections and addresses (D-233)

The trip PDF is a printable backup for before and during a trip, and it's often
handed to someone else: a house-sitter, a driver, family (YONDER-311). So the
person chooses what goes in. Agreed with the owner on 2026-11-10.

- **Choices**, made under the Export PDF button on the trip page and passed as
  query flags on `GET /trips/{id}/timeline.pdf` and
  `GET /api/v1/trips/{id}/timeline.pdf`. A flag left out keeps today's PDF, so
  older app builds get exactly what they got before.

  | Flag | Default | What it controls |
  |---|---|---|
  | `times` | on | Clock times: the time column, "Check-in"/"Check-out" rows and every date-time field. Off prints the days and what happens on each, but not *when*. Knowing when someone is out is the risky part of a handout. |
  | `addresses` | on | Every address: typed ones (a stay's or restaurant's address, a tour's location, a venue, a car-rental desk), the address found on the map (below), airport addresses, and "Open map" links. |
  | `maps` | on | The trip map, the per-drive route maps and the "Getting there" flight map. They're the bulk of the file. |
  | `details` | on | The rest of each item's fields: confirmation codes, phone numbers, seats, notes. |
  | `packing` | off | The downloader's **own** packing list (D-123), grouped by bag, without "Suggested" or "Not needed" lines. |
  | `discover` | off | The downloader's own Discover research (D-123, 4.1): a section per topic. Under it the form offers a box for each topic the person has research in (weather, currency, plugs, visa, safety, events, food, language, AI research; packing is its own section), all ticked; unticking one leaves it out. The form and the API send them as repeated `topic=` values; a request that names none gets every topic. |

  The timeline itself (the days, each item's title, and who it's for) is always
  in. A viewer (D-199) gets neither packing nor Discover, whatever they ask.
- **Addresses come from what's already stored.** Typed addresses print as they
  are. When an item was located by name only (a restaurant, a tour), locating
  keeps the street address Photon returned on its map pin, as Run·dere-owned
  data (rule 5). Making the PDF never looks anything up. An airport's address is
  its name, city and country from the bundled table (D-147). A pin dropped from a
  map link has no address unless one was typed.
- A found address is labelled **Address (from the map)**, so nobody mistakes it
  for one the booking gave.
- **Upgrading:** pins made before this keep no address until they're located
  again. The server does that once by itself after upgrading (`app/upgrade.py`):
  two minutes after start it runs `locate-activities`, which redoes only the pins
  that lack an address, and records it in `server_settings` so it doesn't run
  again. If it fails it runs at the next start. So does it when pins stayed
  unlocated because no geocoder was configured or reachable (D-146): it is
  recorded only once Photon answers or there was nothing to locate, and the
  operator can run `python -m app.cli locate-activities` instead. The PDF never
  fills a missing address in itself; it prints what the pins hold.

## 14. What's new after an upgrade (D-234)

When the server is upgraded, each person sees once what changed for them
(YONDER-367). Agreed with the owner on 2026-11-11.

- **The notes are hand-written and ship in the image.** `app/release_notes.md`
  has one section per version, newest first, in plain language for the people
  using Run·dere: what they'll notice, not the PR list. Each section has
  `### For everyone` and, when needed, `### For admins` (setup steps such as an
  environment variable or a one-time command). The release PR writes the section
  (RELEASING.md). A test fails if the version in `app/config.py` has no section,
  so no release ships without notes; a patch with nothing to say writes "Fixes
  and small improvements". Nothing is fetched at run time (D-146). The
  auto-generated GitHub release notes stay, for developers.
- **Who has seen what.** `users.seen_version` is the last version whose notes
  the person closed. It's set to the running version when an account is created,
  so a new person isn't shown history. An existing account with none yet (the
  first upgrade with this feature) was to be shown only the running version's
  notes; D-247 amends that: such an account is treated as having seen everything
  before 5.0.0, so it is shown every version from 5.0.0 up to the running one
  (still newest first, at most five), because the column arrived in 5.0 and an
  empty value can only mean an upgrade from 4.x, whose 5.0.0 notes carry the
  upgrade steps.
- **When it shows.** On the first full page load of the web app after the
  version changes, even in a session from before the upgrade (sessions last
  weeks, so waiting for a sign-in could mean never). It's a dialog over the page
  listing every version newer than `seen_version` up to the running one, newest
  first, at most five, then "See all release notes". **Got it**, Esc or the close
  button records the running version as seen. If those versions have nothing to
  show this person (admin-only notes for a non-admin), it records them silently.
  Not on the demo server (D-198), and not on htmx partials.
- **Admins see more.** `For admins` items show only to admins (`users.is_admin`),
  in the same dialog, under their own heading.
- **About links to all of it.** The About page gets a **Release notes** link to
  `/about/release-notes` (every version from the bundled file, admin items to
  admins only; signed in only), and a **GitHub releases** row, next to Source
  code, that every visitor sees.
- **The apps.** `GET /api/v1/release-notes` returns the versions the caller
  hasn't seen (`?all=1` for every version), and `POST /api/v1/release-notes/seen`
  records the running version. `seen_version` is the same column, so someone who
  reads the notes on the web isn't shown them again in the app, or the other way
  round. Each version comes as `{version, date, everyone: [...], admins: [...]}`;
  `admins` is empty for a non-admin. Items are short Markdown strings (bold,
  links, code). The iOS and Android apps show them in their 5.0 updates.

## 15. Travel themes and scenery (D-237–D-240)

Five travel themes ship in 5.0 on top of Base: **Desert, Coast, Forest, Metro
and Winter**, each with a light and a dark mode, and each with a landscape
"scenery floor". Agreed with the owner on 2026-11-12 (Winter added 2026-11-13).
The design source is the Run·dere design system's Travel themes proposal; this
section is what the code has to do.

### What a theme is (D-237)

- **Colours only.** A theme overrides the 15 semantic `rd-*` colours,
  `rd-shadow-raised` and a new glow colour, for one light and one dark mode.
  Type, spacing, radius, motion, components and what highlight, success and
  danger mean don't change. The web already reads only semantic tokens (D-161),
  so a theme is one CSS block per mode.
- **Two axes.** The **theme** is per account (`users.ui_theme`, default `base`)
  and follows the person to every device. The **mode** (dark, light, match
  device) stays per device (`tx-theme` on the web, D-201; app storage on iOS and
  Android). Signed-out pages (auth card, About) and the trip PDF stay Base.
- **Themes are packages, not an enum.** Each is a folder, `design/themes/<id>/`:
  `theme.json` (id, name, description, version, `light` and `dark` palettes, the
  scene colours, and `tags` such as `desert`, `coast`, `forest`, `urban`,
  `snow`) plus `scene.svg`. Base stays in `design/tokens/tokens.json`.
- **One generator.** `scripts/build_tokens.py` writes `tokens.css`,
  `RundereTheme.swift`, `RundereTheme.kt`, the fixed-colour scene exports and a
  `themes.json` manifest from the packages. CI fails when the outputs are stale
  (like `uv lock --check`). This replaces editing the four mirrors by hand.
- **Guardrails, checked in CI for every theme and mode:**
  1. text, text-secondary, text-muted, accent, highlight, success and danger are
     at least 4.5:1 on bg, surface and surface-raised; on-accent is at least
     4.5:1 on accent and accent-hover;
  2. accent, highlight, success and danger differ by lightness or hue family;
  3. one accent, and highlight stays an amber/gold signal in every theme, so
     "next up" reads the same everywhere.
- **Web.** `tokens.css` gains `:root[data-travel="<id>"][data-theme="dark|light"]`
  blocks. The base templates render `data-travel` server-side, so there is no
  flash and no CSP change; `theme.js` still handles only the mode. Two fixes
  come with it: the Places map cluster's `color:#fff` becomes `--rd-on-accent`,
  and the hard-coded Beacon-blue focus glow and `--rd-glow` read a per-theme
  `--rd-glow-color`.
- **API.** `GET /api/v1/auth/me` (and the `user` of every token response)
  returns `ui_theme`, `resolved_theme` and `scenery`; `PATCH /api/v1/auth/me`
  sets `ui_theme` and `scenery` (first-party only: the web and the apps, not
  connected apps or API tokens), and rejects an unknown id with 422. `ui_theme` is a string
  checked against the manifest; an unknown or removed theme falls back to
  `base`. It is the person's own preference: only they read or write it. The
  same fields go into `contracts/ios` and `contracts/android`.
- **Apps.** iOS replaces the `static let` colours with an `RDPalette` looked up
  by theme id and injected through the SwiftUI environment; Android's
  `RundereTheme()` takes a theme id as well as `darkTheme`. Neither hard-codes
  a closed list of themes. Both cache the last theme for the first frame and
  refresh it from `/me`. On Android, dynamic colour stays opt-in and wins over
  a travel theme when on.
- **Accessibility.** When the OS asks for forced colours or high contrast, Base
  applies. Each release gets a screenshot pass of Trips, Review, Places and
  Account in all ten theme and mode combinations.

Starting values (light / dark). The theme packages become the source of truth
once they exist.

| Role | Desert | Coast | Forest | Metro | Winter |
|---|---|---|---|---|---|
| `rd-bg` | `#F5EEE3` / `#1E150E` | `#F3EEE4` / `#071C28` | `#F1F3EC` / `#0E1711` | `#F2F2F0` / `#121316` | `#EEF3F9` / `#11142A` |
| `rd-surface` | `#FFFBF5` / `#2A1E15` | `#FFFDF8` / `#0C2836` | `#FBFCF8` / `#15221A` | `#FFFFFF` / `#1B1C20` | `#FAFCFF` / `#181C37` |
| `rd-surface-raised` | `#FFFFFF` / `#36281C` | `#FFFFFF` / `#133647` | `#FFFFFF` / `#1D2E23` | `#FFFFFF` / `#25262B` | `#FFFFFF` / `#212645` |
| `rd-border` | `#DCCBB3` / `#4E3A29` | `#D8CCB8` / `#1F4A5E` | `#CBD3C2` / `#2E4636` | `#CFCFCB` / `#3A3C43` | `#C5D2E3` / `#353B62` |
| `rd-border-subtle` | `rgba(74,50,30,0.12)` / `rgba(230,210,180,0.14)` | `rgba(18,50,74,0.10)` / `rgba(200,225,235,0.14)` | `rgba(23,38,28,0.10)` / `rgba(200,220,200,0.14)` | `rgba(30,30,32,0.10)` / `rgba(220,220,225,0.14)` | `rgba(20,36,64,0.10)` / `rgba(210,215,245,0.14)` |
| `rd-text` | `#3A2A1C` / `#F2E6D6` | `#12324A` / `#F1E9DC` | `#1A2A1F` / `#E7EEE4` | `#1C1D20` / `#ECECEE` | `#15233D` / `#ECEEFA` |
| `rd-text-secondary` | `#5E4835` / `#D2BFA6` | `#5A4632` / `#D4C2A6` | `#435446` / `#B8C6B6` | `#45474D` / `#BDBEC4` | `#3D4F6E` / `#BCC1DE` |
| `rd-text-muted` | `#735C49` / `#B09B82` | `#6B5743` / `#B4A388` | `#56655A` / `#93A493` | `#5C5E65` / `#9A9CA3` | `#526382` / `#9CA2C4` |
| `rd-accent` | `#0F6464` / `#5CC8C0` | `#0B5E8E` / `#5EC2E6` | `#2F6A43` / `#86CF94` | `#AD2766` / `#FF7AB6` | `#4A50B5` / `#AAB2FF` |
| `rd-accent-hover` | `#147A7A` / `#8ADBD4` | `#1471A6` / `#8FD6EF` | `#3A7F52` / `#A8DEB1` | `#C3347A` / `#FFA3CB` | `#5A61C7` / `#C6CBFF` |
| `rd-on-accent` | `#FFFFFF` / `#1E150E` | `#FFFFFF` / `#071C28` | `#FFFFFF` / `#0E1711` | `#FFFFFF` / `#121316` | `#FFFFFF` / `#11142A` |
| `rd-highlight` | `#8A5508` / `#E9B04A` | `#8A5C08` / `#F2B544` | `#875307` / `#E9B04A` | `#855A08` / `#F5C542` | `#855A08` / `#F2B544` |
| `rd-success` | `#2B7A4B` / `#5CC48A` | `#1B7449` / `#4CC38A` | `#16756A` / `#4CC3B0` | `#1C774C` / `#4CC38A` | `#1C774C` / `#4CC38A` |
| `rd-danger` | `#B5382A` / `#F27A66` | `#C23B30` / `#F2766B` | `#B0373F` / `#F2786E` | `#B3341C` / `#FF7F5C` | `#B5303F` / `#F57A82` |
| `rd-focus-ring` | `#147A7A` / `#8ADBD4` | `#1471A6` / `#8FD6EF` | `#3A7F52` / `#A8DEB1` | `#C3347A` / `#FFA3CB` | `#5A61C7` / `#C6CBFF` |

Desert pairs sand and umber with an agave-turquoise accent; Coast, dry sand and
deep sea with an ocean-blue accent and driftwood secondary text; Forest, lichen
and forest floor with a pine accent, with success moved to teal; Metro,
concrete and asphalt with a neon-rose accent (owner, 2026-11-13), with danger moved toward
orange-red; Winter, snow and blue-hour indigo with a periwinkle accent (kept
more violet than Base's Beacon blue) and a berry-red danger.

### The mark (D-238)

In a travel theme the mark and wordmark ink in `rd-text`, so they sit on the
theme's grounds. This amends the design README's "Silver 100 on dark, Night 800
on light", which still holds for Base. The mark never takes the accent, and the
glow stays dark-grounds-only.

### The scenery floor (D-239)

- **One landscape per theme**, drawn as flat shapes: Desert has mesas, dunes and
  saguaro; Coast, sea and sand with a headland lighthouse and a palm; Forest,
  hills and two rows of pines; Metro, a skyline whose windows and street lamps
  light up at night; Winter, snowy peaks and pines, a ski chalet with lit
  windows and a snowman.
  Work (5.1, D-260): an office supertall beside a park, with lit windows and
  fewer people at night, and a dog and a cat.
  Vegas (5.3, D-303): a slot-machine tower on a neon strip, the one loud scene.
- **It's the floor, never the wallpaper.** On the web it's the last element of
  the page, full width, keeping the scene's 6:1 shape (at least 96px and at
  most 320px tall), cropped to the middle of the scene on narrow screens
  (`xMidYMax slice`). A fixed 150px floor sliced the top off the art on any
  window wider than about 900px (YONDER-372, found on NEXT). It's never `position: fixed`
  and never behind text. The page shell becomes a full-height column so the
  floor sits at the window's foot on short pages.
- **Token-coloured.** The scene is one inline SVG whose fills use nine
  `rd-scene-*` colours (far, mid, near, feature, detail, sun, light, star,
  foam), so the same file draws day and night. CI checks that far, mid and near
  stay under 2.5:1 against `rd-bg` and feature stays at about 3:1 or less; sun
  and the lit points are exempt.
- **Apps.** Fixed-colour exports per mode: vector image sets with Any/Dark
  appearances on iOS, VectorDrawables with `drawable-night` on Android. They
  show under Today's content, in empty states and at the end of a trip's
  timeline: never behind list rows, the tab or navigation bar, or the Capture
  button. In compact-height landscape (a phone on its side) the floor is a
  shorter band, sized to fit, under the same rules (D-246).
- **The person controls it.** `users.scenery` (default on) is a switch in
  Account › Appearance. Base themes have no scenery, and it's off in print and
  with forced colours.
- **Not in 5.0:** motion (a later, Reduce-Motion-aware option), photos and
  per-destination scenes.

### Selection modes and new themes (D-240)

5.0 ships fixed themes only, but builds the two things that let the server
choose later without a client change:

- **`resolved_theme`.** The server turns `ui_theme` into a concrete theme on
  every request; pages render `data-travel="{{ resolved_theme }}"` and the apps
  draw `resolved_theme`. In 5.0 it equals `ui_theme`.
- **`GET /api/v1/themes`** returns the manifest (id, name, version, palettes,
  scene colours and scene files per mode), so the apps can fetch a theme newer
  than their build. An app that can't draw part of a newer theme uses its
  palette without scenery (D-146).

After 5.0, `ui_theme` may also hold a mode:

- `random` (**Surprise me**): one travel theme per person per day, seeded by
  user and date, so pages don't change between loads.
- `next-trip` (**Match my next trip**): the current or next trip's own
  `trips.theme` if the person set one, otherwise a suggestion from the trip's
  destination: first the theme `tags` against what Run·dere already knows about
  the place (Photon's place class, the bundled airport and city data), then the
  configured LLM when AI is on (D-228). With neither, the person's fallback
  theme applies. Suggestions come from places only, never from the people on
  the trip, and the person can always change them.

New themes after 5.0 (Jungle, Savanna, a sci-fi Orbit, …) are new packages that
pass the guardrails: no migration and no app release.

### Surprise me and the server's default theme (D-257, D-258)

> **Agreed with the owner on 2026-11-24 and 2026-11-25; built in 5.1
> (YONDER-416).** Match my next trip (`next-trip`, YONDER-417) follows in its
> own change and reuses everything here.

- **D-257: Surprise me, every day or every week.**
  - `ui_theme = random` turns it on. `users.theme_every` is `day` (the default)
    or `week`, as the person chooses. Nothing rotates per sign-in, so pages stay
    stable.
  - **Which theme.** Every travel package in the manifest is in the rotation,
    never Base, with no exclusions for now. The server walks them in manifest
    order from an offset fixed per person (a hash of their account id), one step
    per period. Two periods in a row never get the same theme while there are
    two or more packages. It's the demo's daily rotation made per person.
  - **The period** is the person's own date (D-187): the day, or the week
    starting on Monday. Nothing is stored and nothing has to run: every page,
    device and app works out the same theme for the same period.
  - `random` and `next-trip` are modes, never package ids. The manifest
    ignores a package that takes either name, and `/api/v1/themes` never lists
    them.
  - **Older apps** keep working. `ui_theme` stays a string, and they draw
    `resolved_theme` (D-240), so their picker just shows no theme selected.
  - **The apps.** `PATCH /api/v1/auth/me` accepts `ui_theme: "random"` and
    `theme_every`, and `/auth/me` returns `theme_every`. Capability
    `theme_surprise` (D-244). The data export (D-241) includes `theme_every`.
- **D-258: The server's default theme.**
  - An admin chooses it on Account → Appearance: any theme, or Surprise me.
  - Every account made after that starts with it, whichever way it was made
    (sign-up, SSO, proxy, an admin). Existing accounts keep what they have.
  - A stored theme whose package has gone falls back to the server default,
    then to Base.
  - It's a server setting (`appearance.default_theme`), and Base until an
    admin sets one.

### Match my next trip (D-259)

> **Agreed with the owner on 2026-11-25 and 2026-11-29; built in 5.1
> (YONDER-417).** It amends D-240: the local model proposes a trip's theme, and
> there is no keyword-matching step.

- **The mode.** `ui_theme = next-trip`. It's an alternative to Surprise me, not
  combined with it.
- **Which trip.** The ongoing trip first, else the very next one by start date
  (no look-ahead window), among the person's own trips and the ones they travel
  on (`scope.filing_trip_filter`). A trip only shared with them to view, or one
  an admin sees through support access (D-211), is never "their" next trip.
  - "Ongoing" is the Trips list's own rule (D-255), so a trip whose last day is
    done has stopped counting.
  - Trips with no start date are skipped.
- **The trip's theme, in this order:**
  1. The trip's own theme (`trips.theme`), when someone who can edit the trip
     chose one. It's an override: a trip to Rio may be proposed as Coast, but on
     a work trip the person picks Metro.
  2. The theme the local model proposed (`trips.theme_suggestion`).
  3. The person's own theme for when no trip decides (`users.theme_fallback`: a
     theme, or Surprise me).
  4. The server's default (D-258), then Base.
- **The proposal.**
  - The configured model (D-228, under Discover's AI setting: it sees only
    public place facts) is given the trip's destinations and its months of
    travel, and the installed travel themes (id, name, description, tags). It
    must answer with exactly one of those ids. Vail in February may be Winter,
    and in July Forest.
  - **Destinations are place-level only.**
    - The cities of the airports the trip flies into, from the bundled table,
      leaving out the city it starts from.
    - Without flights, the city and country of its located stays.
    - Never people's names, the trip's name or notes, a street address, or
      anything about the travellers (no stereotype profiles).
  - It's made in the background, never while a page waits, and kept on the
    trip with a fingerprint of what it was made from: the destinations, the
    months and the installed themes. A change to any of them makes a new
    proposal the next time the trip is looked at. With AI off, or the model
    unreachable, there is no proposal and the order above moves on (D-146).
- **Where it's set.**
  - The trip's edit form has a Theme choice: "As proposed (…)" or any theme.
  - Account → Appearance has a Match my next trip card, with the "Otherwise"
    theme.
  - The apps: `PATCH /api/v1/auth/me` takes `ui_theme: "next-trip"` and
    `theme_fallback`. `PATCH /api/v1/trips/{id}` takes `theme` (`""` clears
    it). Trips carry `theme` and `theme_suggestion`. Capability
    `theme_next_trip` (D-244).
  - The data export includes `theme_fallback` and each trip's `theme`.

### Work, a theme that's chosen, not matched (D-260)

> **Agreed with the owner on 2026-12-06 (the theme) and 2026-12-07 (D-260);
> built in 5.1 (YONDER-423).** It amends
> D-259's "the installed travel themes".

- **Work** is a sixth travel theme, a Metro variant for business travel: Metro's
  concrete and asphalt grounds, text and signals, with a calm steel-navy accent
  (`#2E4A6E` / `#93B4D8`, hover and focus `#3B5D87` / `#B7CEE8`) in place of the
  neon rose. Its floor is one generic stepped, banded office supertall (no real
  building) beside a park with trees, a path, a pond and lamps; the tower's
  windows light up at night. Small figures go in and out of the door by day,
  with a few walkers, a dog and a cat on the path and a hedge. Fewer people show
  at night: the door crowd is drawn in `foam`, which in dark mode is the
  tower's own `feature` colour (one scene draws both modes, D-239). Tags:
  `work`, `business`, `office`, `urban`.
- **D-260: chosen, never proposed.** A theme package may set `"match": false`. Match my
  next trip's model is never offered such a theme, because nothing about a
  trip's destination or months says it's a work trip (there is no trip-purpose
  signal). It's left out before the proposal's fingerprint is taken, so
  installing it doesn't make every trip ask again. Work is the only such theme.
- **Everything else treats it as any theme:** a person's `ui_theme` and
  `theme_fallback`, a trip's own `theme` (the way to say "this one is a work
  trip"), the server's default (D-258) and the Surprise me rotation (D-257).
- `match` is in the generated `themes.json` and the server's own manifest only;
  `GET /api/v1/themes` doesn't serve it, as the apps never propose themes.

### Vegas, the loud one (D-303)

> **Asked for by the owner on 2026-12-31** ("more Casino and Vegas like", with
> "lots of spectacle"). It amends D-239's quiet floor for this theme.

- **Vegas** is a seventh travel theme, a Metro variant for casino resort cities.
  Metro itself doesn't change. Metro's concrete becomes velvet: a violet-black
  ground at night and champagne by day, with a neon-magenta accent (`#A8107C` /
  `#FF74D0`), a gold highlight, a felt-green success and, in dark mode, a cyan
  focus ring. Tags: `casino`, `las vegas`, `neon`, `nightlife`.
- **The scene** is a casino tower built as a slot machine, between hotel slabs with
  a card suit in neon on each, a big wheel, dice, chips, a cocktail sign, palms,
  fountains, searchlights and fireworks, over a casino carpet. All of it is
  generic and original: no real building, sign, name or logo.
- **D-303: loud in the lit things only.** Buildings keep D-239's contrast limits.
  The spectacle is in the roles D-239 exempts (`sun`, `light`, `star`, `detail`,
  `foam`), drawn as neon and bulbs. Text never sits on the floor, and the text and
  signal colours meet the same 4.5:1 guardrails as every theme.
- **It moves, gently.** On the web a scene may mark shapes `rd-lit-1..3` (a running
  string of bulbs) and `rd-burst-1..3` (a firework). They move only under
  `prefers-reduced-motion: no-preference`, never flash more than once a second, and
  stop with the scenery switch. A still scene (reduced motion, the apps' PNGs) shows
  everything lit. Vegas is the only scene that uses them.
- **Match my next trip proposes it** (unlike Work, D-260): here the destination does
  say it. Its description names casino resort cities so the model keeps Metro for
  other cities. As with any new theme, each trip is asked about once more.

### What the server can do (D-244) and scenes as PNG (D-245)

- **Capabilities.** `GET /api/v1/auth/methods` (unauthenticated, so an app reads
  it before and after sign-in) returns `capabilities`, a list of stable lowercase
  names from `app/capabilities.py`: `trip_pdf_flags`, `release_notes`,
  `places_suggest`, `places_lists`, `themes`, `theme_scene_png`, `trip_create`
  (`POST /trips`), `trip_roster` (`/trips/{id}/travelers`), `trip_map`
  (`/trips/{id}/map`, §17), `theme_surprise` (Surprise me, D-257),
  `theme_next_trip` (Match my next trip, D-259), and where the
  web has them, `data_export` and `account_delete`. An app gates a feature on its
  name, not on a 404 or the version. Names are only ever added; an unknown name
  is ignored. A name is absent when the feature doesn't work on that server (no
  export or deletion with sign-in off or on a demo server). The list is on
  `/auth/methods` only, not on `/auth/me`.
- **Scene PNGs.** `/api/v1/themes` adds `light_png_url`, `dark_png_url` (2x,
  2880×480) and `light_png_3x_url`, `dark_png_3x_url` (4320×720) to each
  theme's `scene`: transparent, same drawing as the SVG. iOS can't draw a
  fetched SVG, so a theme newer than the build still shows its scenery without an
  app release. `scripts/build_tokens.py` renders them (`scripts/scene_png.py`,
  Pillow only) beside the SVGs as `scene-<mode>@<n>x.png`; `--check` fails when
  one is missing or its SVG changed. Android keeps using the SVG.

## 16. Proposed and firm times on the timeline (D-252–D-254)

> **Agreed with the owner on 2026-11-25 and 2026-11-26; built in 5.1.**
> YONDER-406 (proposals) and YONDER-209 (drag and drop) are designed here
> together. If another 5.1 branch claims D-252–D-254 first, renumber these
> before merging.

A plan changes before it's booked. Several people may each want something at
2 PM. An agent may suggest a dinner without knowing whether it fits. Today
anything added to a trip is final the moment it lands, and every traveller and
viewer sees it. This section adds a second, tentative time to each timeline
item. The **firm** time is what the trip runs on. The **proposed** time is what
someone suggests, and it changes nothing until it's **locked in**. The owner
agreed the rules on 2026-11-25 (YONDER-406). What follows turns them into a
model, an API and a screen.

### 16.1 The model (D-252)

- **Two sets of times on `TripActivity`.**
  - **Firm** stays where it is today, in `values["when"]` and
    `values["endWhen"]`, with `starts_at` as its denormalised copy. Every
    existing reader and every older app build keeps working on firm times
    without change.
  - **Proposed** is new: `proposed_start` and `proposed_end` (ISO local,
    `YYYY-MM-DDTHH:MM`, nullable), plus `proposed_by` (user id) and
    `proposed_at`. All of it lives in migration 0060 (0057 went to the trip
    map, §17, 0058 to Surprise me, D-257, and 0059 to Match my next trip,
    D-259),
    together with `User.day_start_time` (16.3).
- **There's one proposal per item.** Several items can be proposed for the
  same slot. When two editors move the same item, the last write wins, and the
  card says who proposed it ("Ben proposed 2:00 PM").
- **Status is derived, never stored.** Storing it as well could drift from the
  times.

  | Firm | Proposed | Status | Shows as |
  |---|---|---|---|
  | date + time | none | **firm** | as today |
  | date + time | a time | **firm, change proposed** | at the proposed slot, dashed, "was 4:00 PM" |
  | date only | times | **firm date, proposed times** | on its firm day, times dashed |
  | none | date + time | **proposed** | at the proposed slot, dashed, "Proposed" badge |
  | none | none | **proposed, unscheduled** | in **Unscheduled** |

- **What counts is the firm date.** An item counts towards planning if it has a
  firm date. It counts on that date, at its firm time if it has one. Planning
  means the budget, packing, the PDF, the dashboard, Discover's trip context,
  the map and external pushes. So a date-only hotel still counts on its nights,
  but a pure proposal counts for nothing. A budget row linked to a pure proposal
  (`TripBudgetItem.activity_id`) is left out of the totals and marked
  "proposed".
- **How an item starts out.**
  - **Firm** when a person adds it with a time: typed into the web or app
    editor, or a captured booking.
  - **Proposed and unscheduled** when it's added with no date. That covers a
    Discover item, a saved place filed undated and an undated capture.
  - **A timeline Note is always firm** (owner, 2026-11-26), with or without a
    date, and never a proposal. It can't be dragged into a proposal, locked or
    unscheduled, and viewers see it as they do today. An undated Note sits in
    a **Notes** group at the end of the timeline, separate from Unscheduled.
    Discover research notes aren't timeline items and aren't affected.
  - **Agents always propose** (D-254). An agent's times land in the proposed
    columns, whatever it sends.
- **Hotels get tentative times.** A lodging item with a firm date and no firm
  time gets a proposed check-in of **3:00 PM** and check-out of **11:00 AM**.
  - These go into the proposed columns only. They never reach `values["when"]`,
    an export or an external write, so D-06 holds and no time is invented as
    firm.
  - They're seeded once, when the item is created or when the migration first
    runs, never on a later save. If someone clears them, a re-save or
    re-commit doesn't bring them back.
- **This amends D-210.** An item with no date is now a proposed, unscheduled
  item. The timeline group is renamed from **Date not set** to **Unscheduled**.
  Production has none today, so nothing visible changes there. The migration
  writes no rows for them, because their status follows from having no firm
  time.
- **Recaptures stay safe to re-run.** The commit upsert (`committing.py`, on
  `source_item_key`) rewrites the firm times as it does today. It keeps a
  pending proposal, unless the new firm time now equals the proposed one; then
  it clears the proposal. Re-running a commit changes nothing.

### 16.2 Who sees what (D-252)

- **Editors** (owner, traveller, admin; `can_edit_trip`) see and change every
  proposal.
- **Viewers** (a view-only share, support access) never see a proposal.
  - Pure proposals are left out of every viewer read path: the trip page,
    `GET /api/v1/trips/{id}`, the activities list, MCP `get_trip`, the PDF, the
    Trip Map data (YONDER-413) and the archive export a viewer can make.
  - A firm item with a pending proposal shows at its firm time, with no hint of
    the proposal.
- **One helper decides all of this.** `scope.py` gains
  `visible_activities(session, user, trip)`, and every reader goes through it.
  No path filters on its own.

Every reader of `TripActivity` and what it uses:

| Reader | Uses | Proposals for viewers |
|---|---|---|
| Trip page timeline (`timeline_day_groups`) | editors: the proposed slot if there is one, else firm; viewers: firm | hidden |
| `api_v1` snapshot, activities, `_activity_out` | both sets of times, labelled | hidden; proposed fields null |
| MCP `get_trip` | both sets of times, labelled | hidden |
| Trip PDF | firm, locked-in items only (owner, 2026-11-26); a date-only hotel prints on its dates, without times | n/a (left out for everyone) |
| Costs, budget totals (`costs.py`, `expenses.py`) | firm; pure proposals left out | n/a |
| Packing (`planning/context.py`, `runner.py`) | firm; pure proposals left out | n/a |
| Discover context (`discovery_jobs.py`, `discover/runner.py`, `discover/places.py`) | firm; pure proposals left out | n/a |
| Dashboard "next up" (`dashboard.py`) | firm only | n/a |
| Map and geo (`geo.py`, 413's endpoint) | editors: optional "show proposals" layer; viewers: firm | hidden |
| Archive export (`archive.py`) | both sets of times, labelled | hidden for a viewer's export |
| AdventureLog / AirTrail push | firm only | n/a |
| Places "filed on" (`places.py`) | any item, proposed included (it's on the trip) | n/a |
| Purge, who, demo seed | unaffected | n/a |

### 16.3 Moving and locking (D-253)

- **Dragging writes a proposal.** Dragging any item, firm or proposed, writes
  only its proposed times. The duration is kept: the end moves by the same
  amount as the start. A firm item keeps counting at its firm time until it's
  locked.
- **The main timeline moves items by day and by order** (owner, 2026-11-26).
  An item is dropped onto a day, before or after an item already there. The
  drop sets the proposed start like this:
  - **Onto an empty day:** the person's **day start** time. This is a new
    account setting, `User.day_start_time` (default **8:00 AM**), shown on the
    account page and returned by `/api/v1/auth/me`.
  - **After an item:** one hour after that item starts.
  - **Before the day's first item:** one hour before it starts.
  - The time is kept within that day (never before 00:00 or after 23:59).
    The person then taps the proposed time to set it exactly.
  - The drop can't take a time from its position on the screen, because the
    timeline is a list of days, not an hour grid. The hour-by-hour **day view**
    is a separate feature (16.7).
- **The apps can drag more precisely.** The move endpoint (16.5) takes either
  a placement (a day, plus an item to go before or after), which the server
  turns into a time by the rules above, or an exact start. The apps use the
  exact start, snapped to **30 minutes**. The web sends a placement.
- **Locking is one action.**
  - **Lock** on one item copies the proposed times into the firm times and
    clears the proposal.
  - **Lock all** does that for every item on the trip that has a proposed
    time. Unscheduled items have no time to lock, so they stay where they are.
  - There's no confirmation step, but a toast offers **Undo** for ten seconds.
- **Discarding a proposal depends on the item.**
  - On a **firm item with a change proposed**, **Discard** removes only the
    proposal. It never deletes the booking.
  - On a **pure proposal**, **Dismiss** deletes the item (owner) after a
    confirm. **Move to Unscheduled** keeps the item and clears its proposed
    date and time.
- **Firm to Unscheduled goes through proposed** (owner, 2026-11-26). Only a
  proposal can be unscheduled, and the steps always happen in this order:
  1. **Unlock** (one click on a firm item) moves its firm times into the
     proposed columns and clears the firm ones. The item stops counting
     towards planning but stays on its day, dashed.
  2. **Move to Unscheduled** (one click on the proposal) clears its proposed
     date and time.
  - As a shortcut, dragging a firm item onto the Unscheduled tray, or
    choosing **Move to Unscheduled** on it, asks "Unlock and unschedule?" Saying
    yes runs both steps, in that order, in one transaction. That's two clicks
    in all.
- **Move to…** is the non-drag fallback (YONDER-209, accessibility). A menu on
  every card opens a day picker, a time field and Unscheduled. It writes the
  same proposal as a drag.
- **Every one of these needs edit access.** All moves and locks require
  `can_edit_trip`. A viewer or a demo server gets a 403, and the screen offers
  no handle.

### 16.4 The screen

- **Proposal style.**
  - A dashed outline and a muted fill.
  - A small **Proposed** badge on a pure proposal.
  - On a firm item with a change, the old time struck through ("~~4:00 PM~~
    2:00 PM") and "proposed by Ben".
  - A padlock button on each card locks it with one tap or click.
- **The proposals bar.** When any item has a proposed time, a bar sticks to the
  top of the timeline: "**3 proposed changes** · Lock all". Each count jumps to
  the next proposal. The bar is hidden from viewers.
- **The Unscheduled indicator** (owner, 2026-11-25).
  - The Unscheduled tray sits at the end of the timeline, as **Date not set**
    does today. A pill in the trip header ("4 unscheduled ↓") scrolls to it.
  - On a wide screen the tray is a side panel beside the days, so an item can
    be dragged straight onto a day.
  - On a phone the pill opens the tray as a bottom sheet, and an item is
    dragged up out of it.
- **Dragging on the web** (YONDER-209).
  - Pointer events, with a long press (about 300 ms) on touch so the page still
    scrolls, and an immediate drag from the handle with a mouse.
  - It needs no new dependency: about 150 lines of `static/js/timeline-drag.js`
    with HTMX posting the move.
  - While dragging, a live readout shows the time the drop would give
    ("2:00 PM, after Lunch"), worked out by the 16.3 rules.
- **The apps.**
  - iOS and Android get the same states, the same bar and the same tray.
    Dragging is the platform's own (SwiftUI `draggable`, Compose
    drag-and-drop).
  - They gate on the new capability `timeline_proposals` (D-244), and
    `contracts/` gains the fields and the endpoints.
  - An older build without the capability sees a pure proposal as "Date not
    set" and firm items as today. That's an acceptable fallback, and it never
    shows a proposal to a viewer, because the server already hides them.

### 16.5 API and MCP (D-253, D-254)

- **What `ActivityOut` gains.** `plan_status` (`firm` | `proposed`),
  `proposed_starts_at`, `proposed_ends_at`, `proposed_by` (a display name) and
  `counts` (bool). All are null or absent for a viewer.
- **The endpoints** (edit access only):
  - `PUT /api/v1/trips/{id}/activities/{aid}/proposal` moves the item. It
    takes either `{start, end?}` (exact; the apps snap to 30 minutes) or
    `{day, after_id?, before_id?}` (a placement; the server applies the 16.3
    rules). Without `end`, the duration is kept. It returns the proposed times
    it set.
  - `DELETE …/proposal` discards it (firm item) or moves it to Unscheduled
    (pure proposal).
  - `POST …/unlock` turns a firm item into a proposal at the same times.
    `DELETE …/proposal?unlock=true` unlocks and unschedules in one transaction
    (the 16.3 shortcut).
  - `POST …/lock` locks one item.
  - `POST /api/v1/trips/{id}/lock` locks all and returns
    `{locked: n, ids: [...]}`. It takes an optional `ids` to lock just those,
    so the app's undo and a future "lock this day" can use it.
  - The web routes are the HTMX equivalents.
- **Existing writes are unchanged.** `POST`/`PATCH …/activities` with a `when`
  or `starts_at` still write firm times, as older builds expect. A new optional
  `propose: true` sends the times to the proposed columns instead.
- **MCP: agents always propose (D-254).**
  - `add_activity`, `update_activity` and `add_item_to_timeline` write any
    time they're given as proposed. They never touch firm times.
  - The server instructions say so: "the people on the trip lock it in."
  - There's no MCP lock tool. Locking is a person's decision, as a kept Discover
    finding is (D-180).
  - An agent that wants to change a firm booking proposes a new time, and the
    booking stays as it is until a person locks it.

### 16.6 Owner answers (2026-11-26)

Written into 16.1 to 16.3:

- **How a drop sets the time:** the day start (default 8 AM) on an empty day,
  otherwise an hour before or after an item. The apps can be exact to 30
  minutes, and the day view is a separate feature.
- **Firm to Unscheduled:** unlock to a proposal first, then unschedule. There's
  a two-click shortcut that does both, in that order.
- **The PDF:** firm, locked-in items only.

- **Notes:** a timeline Note is always firm, and undated Notes sit in their
  own **Notes** group that everyone can see.

### 16.7 The day view (D-261)

> **The feature agreed with the owner on 2026-11-26; D-261 approved by the
> owner on 2026-12-08; built in 5.1 (YONDER-418).** It is its own feature, not part of 406/209, and
> moves and locks exactly as 16.3 says, through the same endpoints.

Each day on the timeline opens an hour-by-hour grid of that day, where an item's
position is its time.

- **D-261: a day's hour grid, which never changes the day.**
  - A **Day view** button on each day header opens the grid for that day, with
    the previous and next day of the trip a click away. Unscheduled and Notes
    have no day, so they have no day view.
  - **Dragging an item up or down writes a proposal** at the time it's dropped
    on (16.3: the duration is kept, and a firm item keeps counting at its firm
    time until it's locked). The web grid snaps to **15 minutes**; the apps
    keep 30 (owner, 2026-12-08). The start stays within the day; a kept end may
    run past midnight.
  - **It never moves an item to another day.** The grid's moves carry
    `same_day`, and the server refuses (409) a move whose new start isn't on
    the day the item is shown on now. Changing the day stays on the main
    timeline (Move to…, or a drag between days).
  - **What it shows.** Everything the person sees on that day (16.2): editors
    see each item where its proposal puts it, dashed as on the timeline, with
    a padlock on the card and Lock in and Discard in the list under the grid;
    viewers see firm items at their firm times,
    with no handles and no proposals. An item with a date and no time, and a
    timed Note, are shown but can't be dragged; a date-only item sits in an
    **All day** strip above the hours.
  - **Multi-day items show on every day they span** (owner, 2026-12-08): at
    their time on the first day, then in the All day strip ("night 2", "until
    11:00 AM" on the last). They can be dragged only on their first day.
  - **Overlaps sit side by side.** Several items can be proposed for one slot
    (16.1), so items whose times overlap share the width.
  - **Without a drag**, each card has a time field that proposes the same way
    (YONDER-209's accessible fallback), so the grid never needs a pointer.
  - **The apps** draw their own grid on the same endpoints: `PUT
    …/proposal` with an exact `start` and `same_day: true`. They gate on the
    capability `day_view` (D-244), which says the server honours `same_day`.

### 16.8 Tests

- **Per-status reads.** Every status in the 16.1 table shows correctly on the
  web, the API and MCP.
- **Drop rules.** A drop on an empty day uses the person's day start (8 AM by
  default, and their own setting when set). A drop after an item lands an hour
  after it starts, and one before the first item an hour before it. Both stay
  within the day. An exact `start` is used as sent.
- **Unlock and unschedule.** Unlock moves the firm times to proposed, and the
  item stops counting. The shortcut does both steps in order in one
  transaction. Only a proposal can be unscheduled.
- **What counts.** Budget, packing, PDF and dashboard totals include
  firm-dated items and leave pure proposals out. A date-only hotel still counts.
- **Scoping.**
  - A viewer sees no pure proposal and no proposed field on each read path in
    16.2.
  - A viewer, a stranger and a demo server get a 403 or 404 on move, discard,
    unlock, lock and lock all.
- **Notes.** A Note, dated or undated, is firm and visible to viewers. It
  rejects being moved, unlocked or unscheduled.
- **MCP.** `add_activity` with a time leaves the firm times empty.
  `update_activity` on a firm booking leaves its firm time unchanged.
- **Hotels.** The 3 PM / 11 AM defaults are seeded once. After they're
  cleared, a re-save or re-commit doesn't bring them back, and they never reach
  `values["when"]`.
- **Recapture.** It keeps a pending proposal and clears one that now matches.
  Running it twice changes nothing.
- **Migration.** 0060 adds the proposed columns and `User.day_start_time`,
  seeds hotel times for date-only lodging, and leaves undated items untouched.

## 17. The trip map (D-256)

> **Agreed with the owner on 2026-11-24 and 2026-11-25; built in 5.1
> (YONDER-413).**

A **Map** tab beside Timeline shows the trip's timeline on an interactive map.

- **What's drawn.** Everything comes from the pins already stored on each item
  (`TripActivity.geo`, app/trips/geo.py). Opening the map never geocodes or
  routes anything (rule 5). Colours are the PDF's (`maps.KIND_COLOURS`), so the
  two read the same.
  - Flights are great-circle arcs between their airports, with a pin at each.
    An arc over the 180° meridian stays continuous instead of crossing the world.
  - Road trips follow their stored route line. Other travel (trains, ferries,
    taxis, car rentals), and a road trip no router answered, is a dashed straight
    line through its stops, with a pin at each.
  - Stays, restaurants, tours and events are one pin each.
  - Selecting a pin or a line shows the item and links to it on the Timeline.
- **Filters: one toggle per kind, no date filter.**
  - **Flights**: `flight`.
  - **Stays**: `lodging`.
  - **Events & activities**: `event`, `tour` and `dining`. Restaurants stay
    here rather than getting a fifth toggle (owner, 2026-11-29).
  - **Road trips & travel**: `drive`, `train`, `taxi`, `carRental` and `cruise`.

  A type added later belongs to exactly one kind.
- **Remembered per person.** What a person turns off is saved on their account
  (`users.trip_map_hidden`, the kinds hidden), so every trip, device and app
  opens the same way. It's separate from the PDF's choices (D-233). Storing what
  is hidden means a kind added later starts out shown. With sign-in off there is
  nobody to save for, and the browser keeps the choice instead. The data export
  (D-241) includes it.
- **Not on the map: a side panel.** Nothing seems to go missing.
  - Every item with no date yet (Unscheduled, D-210), drawn on the map too if it
    has a pin.
  - Every item with no pin, because it has no place or nothing could be found.
  - Each is listed once, saying which applies, and follows the kind toggles like
    the map.
  - An item located at only one end is drawn as the pin it has and isn't listed.
  - Notes are never on the map or in the panel.
- **Who sees what.** Anyone who can view the trip (`can_view_trip`), including a
  view-only share, sees its map. The map shows what the Timeline shows that
  person. When proposals arrive (§16), a viewer's map leaves them out exactly as
  their Timeline does.
- **No tile server (D-146).** With `TX_MAP_TILE_URL` empty or unreachable, the
  lines and pins are drawn on a plain background, like the PDF's schematic map.
  Tiles come through the server's own tile route (D-218); the browser never
  talks to a tile server.
- **Apps.**
  - `GET /api/v1/trips/{id}/map` returns the kinds (key, label, colour), the
    caller's `hidden` kinds, the drawn `features` and the `unplaced` panel
    entries. Each feature carries its pins and, for flights and travel, its line
    as decoded `[lat, lon]` pairs, so an app draws it without a polyline decoder.
  - `PUT /api/v1/me/trip-map-filters` (`{"hidden": [...]}`) saves the caller's
    choice. Unknown kinds are a 422.
  - Capability `trip_map` (D-244).
  - The iOS and Android contract snapshots are refreshed from the app repos as
    usual. The app work is tracked in their own projects.

## 18. Skills over MCP (D-262)

> **Agreed with the owner on 2026-11-27 (YONDER-419); the skills chosen on
> 2026-12-08; D-262 approved by the owner on 2026-12-08; built in 5.1.**

MCP's skills extension (SEP-2640, `io.modelcontextprotocol/skills`; the SEP
is final since 2026-09-13, the extension spec still beta) lets a server ship skills beside its tools: instructions a client
loads only when a task needs them. Run·dere's research kits were already skill
folders, served as prompts and as zips. This section serves them, and four new
guides, as MCP skills.

- **D-262: Run·dere ships its skills over MCP, static and the same for
  everyone.**
  - **What's served.** Every research kit (`research_kits/<slug>/SKILL.md`)
    and every guide (`skills/<slug>/SKILL.md`). The guides, chosen by the owner
    on 2026-12-08:
    - `rundere-planning`: reading a trip, who may change what, and that
      agents only propose (D-254);
    - `rundere-preferences`: the profile and the trip's combined preferences
      (D-251), never guessing whose a constraint is;
    - `rundere-packing`: the user's own list, regenerated safely;
    - `rundere-saved-places`: the Places Library, dry runs first, filing
      undated or as a proposal.
  - **Where.** All of them are MCP skills and zips (`GET /api/v1/skills`,
    `GET /api/v1/skills/{slug}.zip`). Only the research kits are also
    `research_*` prompts, because the guides are how-tos rather than tasks.
    `/api/v1/research-kits` is unchanged.
  - **On the wire.** The server declares the extension with no settings (so no
    `resources/directory/read`), and answers `skills/list` and `skills/get`.
    Each skill's files are resources at `skill://rundere/<name>/<file>`, listed
    with their SHA-256 digest and size. The header is passed through as
    written. The SDK declares the extension on the 2026-07-28 handshake
    (`server/discover`); the two methods answer on every protocol version.
  - **Graceful (D-146).** A client without the extension never asks for
    skills, and sees the same tools and prompts as before. Its
    `resources/list` now also shows the skills' `skill://` files, which it
    may read or ignore.
  - **Trust.** Skills are files in the repo, reviewed like code. Nothing in
    them is generated per user or holds user data, so every caller gets the
    same answer and a client may cache it for an hour, shared across sign-ins
    (`cacheScope: public`). A skill changes only with a deploy.
  - No new runtime dependency: the `mcp` SDK (2.2 and later) has the
    extension framework. The tests add PyYAML to the dev extra.
  - No skills-capable client had loaded these when they were built; the tests
    check the server against the spec.

## 19. Cancelled timeline items and trips (D-268, D-269)

Plans change after the work is done. A cancelled flight or a called-off trip
shouldn't have to be deleted to stop it counting. Built on
`next` (YONDER-435, YONDER-436). The owner asked for both features and for a
cancellation reason on each (2026-12-15); the other details are proposed, with the
choices still to confirm in §19.5.

### 19.1 A cancelled timeline item (D-268)

- **A person cancels it.** Cancel is a button on the item. It needs no booking
  email, since an airline may never send one.
- **The model.** `TripActivity` gains `cancelled_at`, `cancelled_by` (user id)
  and `cancel_reason` (migration 0063). Nothing else on the item changes, so
  **Restore** puts it back exactly as it was.
- **A reason, optional.** The person's own words, one line, up to 300
  characters. The web asks in a prompt when they press Cancel; the API and MCP
  take `cancel_reason`. It shows on the item and is dropped on Restore.
- **Who.** Anyone who can edit the trip (`can_edit_trip`). Delete stays.
- **What it looks like.** The item stays in its place, struck through with a
  "Cancelled" badge. Viewers see cancelled firm items too. A cancelled pure
  proposal stays hidden from them (§16.2).
- **It doesn't count.** `proposals.counts` returns false for it, so
  Next up, the dashboard, Discover's context, the trip theme, the last-day rule
  (D-255) and the PDF skip it through `counts`. The other readers are brought in
  line one by one: the budget and costs, packing (`planning/`), external pushes,
  route codes, the trip map, the day view and the item count.
- **Money already logged stays.** Costs linked to the item remain linked and
  still count, because the money was spent. Refunds are entered by hand, as
  D-263 has it. A budget row linked to the item is left out of the totals and
  marked "cancelled".
- **A later email doesn't undo it.** A cancellation email that arrives for an
  item already cancelled by hand leaves it in place, where today it would remove
  it (D-263). An `update` rewrites the item's fields and leaves the mark. Only a
  person restores it. What a cancellation email does to an item nobody has
  cancelled is unchanged.

### 19.2 A cancelled trip (D-269)

- **The model.** `Trip` gains `cancelled_at`, `cancelled_by` and `cancel_reason`
  (migration 0063), the reason being optional and the person's own words, as for
  an item. Status is still derived: cancelled overrides what the dates say
  (D-255). There is no general editable status.
- **Nothing is deleted or rewritten.** Timeline, packing, costs, Discover,
  documents, shares and journal links stay. Items aren't marked one by one, so
  **Restore** brings back the trip as it was, including which items were
  already cancelled.
- **Who.** The owner, or an admin for an ownerless trip, as for deleting one
  (`can_manage_trip`): it changes the trip for everyone. Viewers and travellers
  see the badge.
- **Trips list.** A **Cancelled** tab beside Upcoming and Past, shown only when
  the person has a cancelled trip.
- **It's left out of "what's coming".** Home (featured trip, Next up, countdown,
  upcoming count), the trip theme and the Places suggestion skip it. Discover
  runs only when asked, so nothing scheduled needs to skip it. Its items count
  for nothing outside the trip itself.
- **Nothing auto-files into it.** The resolver's date match skips it, so a
  rebooking for the same dates doesn't land in the dead trip. A person can still
  file into it by hand, and the picker labels it "Cancelled".
- **Still usable.** Costs (refunds), the journal and the PDF work as before.
  Retention (D-15, D-196) is unchanged.
- **Cancelling every flight doesn't cancel the trip.** That's a person's call.

### 19.3 API, MCP and the apps

- `ActivityOut` and `TripSummary` gain `cancelled` and `cancelled_at`;
  `ActivityIn`'s patch form and `TripPatch` accept `cancelled: true | false`.
- MCP `update_activity` and `update_trip` take `cancelled`. It's reversible and
  isn't a time, so D-254 doesn't apply.
- **Older app builds.** They don't know the field and would show a cancelled
  item as live, so the API leaves cancelled items out unless the request passes
  `include_cancelled=true`. MCP passes it. Cancelled trips are still listed,
  because hiding one would look like it was deleted; an older build shows it by
  its dates until the app is updated.

### 19.4 Tests

- Cancel and restore, item and trip, keep every linked row.
- A cancelled item counts nowhere in §19.1's list; its costs still count.
- A `supersede` or `update` commit on a cancelled item keeps it, still marked,
  and is safe to re-run.
- A cancelled trip is off Home and auto-filing, and is in the Cancelled tab.
- Scoping: a viewer and another user can't cancel or restore either.

### 19.5 To confirm

Each has a proposed answer above.

1. Cancelled trips get their own tab, not a group under Past.
2. Only the owner cancels a whole trip. The alternative is any traveller.
3. Costs logged against a cancelled item still count.
4. Older app builds don't see cancelled items at all.
5. A hand-cancelled flight stays in AirTrail: Run·dere doesn't write to it for
   this (D-146), and the item doesn't say so yet.

## Build order

1. **D-149 stopgap and its test** (YONDER-191): a possible leak today.
2. **D-147 airport table** (YONDER-190): the prerequisite for everything else,
   and the reason users without AirTrail lose time zones.
3. **D-148 Rundere-first write set** (YONDER-190).
4. **D-150–D-152 per-user connections, secrets and URL safety** (YONDER-192).
   This replaces the D-149 stopgap.
5. **D-153/D-154 documents store and photo references** (YONDER-179,
   YONDER-189), following the capture and journal roadmaps. YONDER-243
   (attachment scanning) ships first; YONDER-179 builds on it under D-196.

## Open questions

- ~~**Metro's accent**~~: neon rose (owner, 2026-11-13; D-237).
- **A server default theme** (D-237): should an admin be able to set the theme
  new accounts start with? Today it is `base` for everyone.
- ~~**Base URL scope**~~ — per user, with an admin allowlist for LAN hosts (D-186).
- ~~**Airport dataset**~~ — mwgg/Airports, refreshed each release (D-186).
- **Thumbnails for photo references:** about 20 KB each. Leaning no for v1
  (YONDER-189).
- **D-133 vs YONDER-188:** is pre-selecting a trip in the compose form consistent
  with "never auto-attach"? Probably yes, because the author confirms on save.

## Decisions (proposed, D-146–D-155)

- **D-146 — Rundere is first-party; AirTrail and AdventureLog are optional
  extras.** The core works with neither configured; integrations live under
  "Advanced". (built 4.8, 2026-10-12)
- **D-147 — Rundere ships its own airport reference data.** A bundled dataset,
  with time zones derived offline where missing. AirTrail can only fill gaps, and
  `airtrail_db_url` is retired. (built 4.8; see D-186 for how AirTrail works
  without it)
- **D-148 — `yonder.activity` is the primary write target.** External targets
  exist only for capture owners with an enabled connection. Trip matching runs
  against Rundere trips first. (built 4.8)
- **D-192 — In review, AdventureLog is optional and second (owner, 2026-10-12).**
  An item filed to a Run·dere trip is ready to approve even when no AdventureLog
  collection matches: the miss no longer puts it in "Needs you", the Run·dere
  activity is its target, and the AdventureLog records wait until a collection is
  picked. A flight's open passenger question still needs you. On the item page the
  **Trip** picker comes first; AdventureLog sits below it, folded and marked
  optional, and only appears when the owner has a connection (D-150). Notes and
  the "what logging writes" preview name the system they mean ("No AdventureLog
  collection matches these dates", never "No trip covers these dates" for an item
  already on a trip), and mention AdventureLog and AirTrail only to people who have
  them connected; each resolution records the `integrations` it saw for this.
  "Log approved" opens as a sheet (design board) and names only the systems its
  writes go to. (built 4.9)
- **D-193 — A taxi is its own kind of trip (owner, 2026-10-12).** Taxis and
  ride-hailing (Uber, Lyft, Bolt…) are ground mode `taxi` and a **Taxi** timeline
  activity (company, from, to, pickup and drop-off times, confirmation), not a
  "Road trip". The older mode `rideshare` means the same and files as a Taxi.
  The extractor is told to use `taxi` (prompt v3); a booked taxi keys on its
  reference like a rental, otherwise on its endpoints. In review, the ground
  *Kind* is a dropdown the reviewer can correct. AdventureLog gets `car`.
- **D-194 — The iOS app signs in with the server's own OAuth; password stays
  (owner, 2026-10-13).** A server supports password sign-in, OAuth/OIDC sign-in,
  or both, per host, and the app uses whatever the host it's pointed at offers
  (`/api/v1/auth/methods`). The app's OAuth runs against **Run·dere's own OAuth
  2.1 server** (YONDER-107), never the IdP directly: `/oauth/authorize` opens
  in `ASWebAuthenticationSession` and shows that host's normal sign-in, so a
  password-only LAN host and an SSO-forced public host both work through it.
  Every server has a **built-in public client `rundere-ios`** (PKCE, upserted at
  startup, redirect `https://rundere.app/auth/callback` — the universal link in
  rundere.app's AASA — set by `TX_OAUTH_APP_REDIRECT_URIS`), so self-hosters
  need no setup. It is **first-party**: no consent screen (signing in is the
  consent), and its tokens may change account settings (sharing, email) like
  the app's password token; registration (DCR or CLI) can never make a client
  first-party. Each signed-in phone appears under Account → Connected apps as a
  "signed-in device" you can disconnect. `/api/v1/auth/methods` names the client
  (`oauth_client_id`); null means "password only" to the app. Supersedes the
  server-brokered OIDC handoff in SPEC-4.2 §3.2 (YONDER-77/104, cancelled).
  (YONDER-235 server side; app side YONDER-175)
  *Amended by D-287 (SPEC-17 §5): from 5.3 an address that requires SSO refuses the
  apps' password sign-in by default, and so does a server that requires a second step.*
- **D-223 — The Android app gets its own built-in OAuth client, on D-194's terms
  (owner, 2026-11-01).** Every server also upserts a public (PKCE), first-party,
  `source="builtin"` client **`rundere-android`** ("Run·dere for Android"), with
  redirect URIs from `TX_OAUTH_ANDROID_REDIRECT_URIS` (default
  `https://rundere.app/auth/callback`, the same path as iOS, opened on Android as
  an App Link verified by rundere.app's `assetlinks.json`). It is separate from
  `rundere-ios` so Connected apps names the platform, one platform can be turned
  off (empty setting) without the other, and grants revoke per client. A code is
  bound to its client, so the shared redirect lets neither app redeem the
  other's. `/api/v1/auth/methods` adds `oauth_clients: {"ios", "android"}` (null
  where not usable; both null on a demo server). `oauth_client_id` stays the iOS
  alias for good, so shipped iOS builds are unchanged. No custom-scheme
  redirects. Extends D-194. (YONDER-353; rundere-server#48) The Android app
  itself is recorded in `SPEC-4.3-android-companion.md`.
- **D-224 — Instants leave the API with a UTC offset; wall-clock times don't
  (owner, 2026-11-04).** A field that says *when something happened* —
  `created_at`, `updated_at`, `generated_at`, `fetched_at`, a journal entry's
  `captured_at`, Discover's `last_started_at` / `last_finished_at`,
  `support_until` — is returned as ISO-8601 UTC with a `Z`. They were already
  stored in UTC (D-142), but SQLite reads them back naive, so clients couldn't
  tell them from wall-clock times. Trip wall-clock values (timeline
  `starts_at`, trip and entry dates) stay zone-less, as D-172 stores them. A
  `captured_at` sent with an offset is converted to UTC before it's stored
  (SQLite kept the digits and dropped the offset). The demo seed's journal
  times are wall-clock at the place and are converted to UTC when seeded.
  **A journal entry's time is shown in the zone it was written in**, not the
  viewer's or the server's, so a note from Lisbon reads 22:15 wherever you
  are (with the zone's abbreviation when it isn't yours). The entry keeps that
  IANA zone as `captured_tz`: the browser's zone from the web compose box, the
  device's zone from the apps (`captured_tz` on `POST /api/v1/journal`; both
  apps send `captured_at` in UTC, so the stamp can't say). Without one, the
  zone at the entry's coordinates; then the viewer's own zone (D-187).
  `JournalOut.captured_tz` returns the zone to show it in, or null.
  (YONDER-355; blocks RUNDEREAND-64)
- **D-149 — External writes are owner-scoped.** Until per-user connections
  exist, only the credential owner's captures produce AirTrail or AdventureLog
  targets. (shipped as D-156; superseded by D-150 in 4.8)
- **D-150 — Integration connections are per user.** Each user supplies their own
  base URL and token, with no admin tokens. "Self" for RULE-10 is the capturing
  user's own traveller. `TX_*` integration env vars are deprecated and used only
  to bootstrap the owner's connections. (built 4.8)
- **D-151 — Credentials are encrypted at rest with a dedicated, rotatable key.**
  AES-256-GCM with row-bound associated data and a versioned keyring.
  Credentials are write-only and never logged. With no key there are no
  connections. (built 4.8)
- **D-152 — User-supplied URLs pass an SSRF policy.** `https` only; private,
  loopback and metadata ranges are blocked and re-checked at connect time; no
  redirects to blocked addresses; timeouts and size caps; an admin allowlist for
  LAN hosts. (built 4.8)
- **D-153 — Rundere stores documents, per user, and never photos, audio or
  receipt images.** A new owner-scoped `documents` store. (proposed)
- **D-154 — Journal photos are references resolved by time and place, verified
  at trip close-out.** This supersedes SPEC-6's `Artifact` media plan.
  (proposed)
- **D-155 — No transaction imports and no receipt OCR.** Expenses are entered by
  hand or pre-filled from bookings. (proposed)
- **D-156 — Server-wide AirTrail/AdventureLog credentials are admin-only until
  per-user connections ship (D-151).** Run·dere is the first-party write path for
  everyone: a non-admin's commit still files onto their Run·dere trip
  (`yonder.activity`); only the AirTrail/AdventureLog targets are skipped (marked
  `no external connection`, never attempted) and counted separately in the toast.
  The AdventureLog create-collection / sync page / push / pull routes, the
  in-review AdventureLog trip picker and the process/reprocess resolve stage's
  target lookups refuse or skip for non-admins. Auth-off and the operator CLI are
  unaffected. Interim for YONDER-191; lifted by YONDER-192. Skipped targets count
  as settled for the item's Logged state, so after 192 an old item needs a
  reprocess to push externally. Still open: the single-capture re-resolve
  (`_reresolve`, per-item edit path) and the Discover airport lookups read the
  owner's accounts without this gate. (superseded 2026-10-12 by D-150: every
  path — batch and single re-resolve, commit, the trip page's AdventureLog
  routes — now uses the capture owner's or acting person's own connection, and
  Discover's airports come from Run·dere's table, D-147.)
- **D-157 — Discovery does not run on a past trip.** A trip is past when its end
  date (its start date when it has no end) is before today; undated trips are
  still planning. `discover.runner.trip_has_ended` is the one check; the web full
  run and per-finding re-run enforce it server-side, and the UI shows "This trip
  has ended" instead of the buttons. Existing findings stay readable. Open
  (YONDER-196): agent-written `save_research` / `save_city_guide` /
  `save_phrases` / `save_safety` are NOT blocked (post-trip notes are
  legitimate), `/api/v1` and MCP have no resolver-run endpoints today, and there
  is no owner override. (proposed)
- **D-161 — The web UI's palette is the design system's tokens.** `design/tokens/tokens.css`
  is served at `/brand/tokens/tokens.css` and linked by every base template (app, trips,
  auth card, SQLAdmin) before the app CSS. `theme.css` and `trips.css` keep their variable
  names as aliases of the semantic `--rd-*` tokens, so dark, light and the `data-theme`
  override come from one place and a change to `design/tokens/` reaches the whole app.
  This replaces `theme.css` as the palette's source (its "D-52" header). Status colours in
  `trips.css` use `--rd-danger`, `--rd-success` and `--rd-highlight`. Type (brand fonts),
  components (44px controls, icons, one primary action) and layouts are separate steps under
  YONDER-202. (proposed)
- **D-165 — Dense screens may use the 32px control size.** Owner decision 2026-10-02: the
  design README's 44px touch target stays the default; every interactive control is at least
  the system's small size (`--rd-control-sm`, 32px). The theme toggle, selects, disclosure
  summaries and tab buttons use the floor rather than 44. Nothing goes below 32. (proposed)
- **D-201 — The web UI is dark until the person picks light.** Owner decision 2026-10-14:
  dark is the default on the web whatever the OS prefers. Every base template (app, trips,
  auth card, SQLAdmin) renders `<html data-theme="dark">` and its pre-paint script keeps
  dark unless the header toggle saved `tx-theme` in this browser. The tokens' OS-following
  light block stays for pages that set no `data-theme`; the iOS app keeps its own rule.
- **D-202 — About is public on every server (YONDER-278; owner, 2026-10-15).** Someone
  who lands on a Run·dere server cold, the demo included, can find out what it is, how to
  say it and how to get the app. `/about` needs no sign-in, and every signed-out page
  links to it ("About Run·dere · Get the app · rundere.app").
  - **What it shows:**
    - the name card with the recorded pronunciation, served by the server;
    - what Run·dere is (D-146 wording);
    - "This server": on a demo, what the demo is (D-198); otherwise, that the server is
      run by its operator and the data stays there, with an optional `TX_SERVER_CONTACT`;
    - Get the app;
    - links to rundere.app, its privacy and help pages, and the source code (the
      AGPL-3.0 §13 offer, now visible to signed-out users).
  - **Never:** anything about the server's users or data. The version is shown only to
    someone signed in.
  - **Get the app:** one "Add this server to the Run·dere app" link,
    `rundere://add-server?url=<origin>` (YONDER-260), serves every phone. The Android app
    must handle the same scheme and parameters (YONDER-282). Only the install links
    differ by platform: `TX_IOS_TESTFLIGHT_URL`, `TX_IOS_APP_STORE_URL` (which replaces
    TestFlight) and `TX_ANDROID_APP_URL` (Android reads "coming later" until it's set).
    Only https:// values are used. The sign-in page shows the compact form, which lists
    only what someone can act on. (proposed)
- **D-203 — Sign-in is on by default (YONDER-293; owner, 2026-10-19).** `TX_AUTH_REQUIRED`
  defaults to `true`. The old default (off, for pre-4.0 single-user installs) meant a
  server that forgot the setting served everyone's trips to anyone who could reach it.
  - A fresh server sends its first visitor to `/setup` to create the admin, so finish
    setup before the host is reachable by others.
  - `TX_AUTH_REQUIRED=false` remains for a trusted single-user LAN, and start-up logs a
    warning while it's off (also when `TX_JWT_SECRET` or `TX_PUBLIC_BASE_URL` is unset).
  - The demo (D-198) already required sign-in; nothing changes there.
- **D-204 — Self-service never claims an existing traveller (YONDER-293; owner,
  2026-10-19).** Being a traveller on a trip gives full edit access to it (D-122), and
  travellers are server-wide, so claiming one opens every trip they're on, whoever owns it.
  - Sign-up (`/register`), the first sign-in question (`/account/sharing`, SSO included) and
    `/account/traveller` only add a **new** traveller by name. A name that already exists is
    refused, so there's no back door by name.
  - Linking an account to an existing traveller is an **admin** action on the Users page,
    audited and notified to the user.
  - Amends D-117 ("pick an existing traveller") and YONDER-145 (any unclaimed one) for
    self-service. `/setup` (the first admin) and admin-created accounts still pick freely.
  - *Amended by D-250 (SPEC-4 phase 2): a name that already exists asks "is that you?" and
    can send an admin a link request, instead of being refused. Still nothing links by itself.*
  - Considered and set aside: matching on email (Run·dere never verifies an address, so a
    typed email would be a takeover) and invite links (they don't cover accounts that
    arrive through an external SSO).
- **D-220 — New accounts are private; sharing with admins is opt-in (YONDER-335; owner,
  2026-10-24).** Amends the 4.1 admin-sharing policy (YONDER-101, migration 0027), under
  which every account shared with admins unless it opted out. An admin then saw and edited
  all of that person's captures and trips, which was too broad for a public, multi-user
  server ("open government, not gaping").
  - *The default is off.* `User.share_with_admins` defaults to false (migration 0045
    changes only the column default). This covers every way an account is made: by an
    admin (web or CLI), by sign-up, through SSO, through the trusted proxy header, and the
    demo login. **Existing accounts keep the choice they have.**
  - *Private means what it did before.* Admins see only the trips the person puts them on
    (the roster or an explicit share). They never see the person's Inbox captures, batches
    or journal. They can still manage the account (deactivate it, link a traveller), and
    the person is told when they do.
  - *The first sign-in question asks people to opt in.* Self-registered and SSO accounts
    are still asked, with "Keep my data to myself" pre-selected; admin-created accounts
    aren't asked. A blank or unknown answer stays private.
  - *A local account always has an email.* An admin never sees a private person's reset
    link and can't set their password or email, so the email is the only way a reset
    reaches them.
    - Sign-up and first-run setup require one.
    - A local account without an email (made by an admin or the CLI, or from before this
      decision) is sent to "Add your email" at every web visit until it saves one, with its
      password asked again. Signing out is the only other way out.
    - The JSON API isn't redirected. The user payload's `email_required` tells the app to
      ask.
    - An email can be changed, never removed.
    - SSO and proxy accounts (the password lives with the provider) and the shared demo
      login are exempt.
  - *Going private never waits on server email.* The old rule that opting out needs SMTP is
    dropped: with private as the default, it would leave people stuck sharing.
    - `opt_out_blocker` stays in the payload and is always empty.
    - On a server without email, a forgotten password can only be reset by whoever runs the
      server (`python -m app.cli set-password`), who can read the database anyway. The
      account page, the sharing question and the payload's `reset_note` say so.
  - *Not changed here:* what an opted-in admin can do. Narrowing that is D-211.
- **D-211 — Admins have no standing access to anyone's data; a person can let them look
  (YONDER-336; owner, 2026-10-26).** Supersedes the 4.1 admin-sharing rule and finishes what
  D-220 began. Being an admin is about running the server (accounts, settings, jobs), not
  about reading people's trips. (built)
  - *Admins are ordinary users for data.* An admin sees another person's trip only when that
    person puts them on its roster or shares it with them, exactly like anyone else. Inbox
    captures, batches and journals of other people are never visible to an admin for being
    one. Ownerless rows stay admin-only (YONDER-186), since nobody else can clean them up.
  - *Support access, granted by the person.* Under Settings → Account a person can turn on
    "Let admins see my trips and Inbox", for 24 hours, 7 days or until they turn it off.
    There's no request flow: on a self-hosted server an admin who needs it asks by email or
    message.
    - **Read-only.** While it's on, admins can view the person's trips (with what hangs off
      them: timeline, Discover, packing, costs) and their Inbox captures and batches. They
      can't edit, approve, file, delete or reprocess anything. The trip's `my_role` for them
      is `viewer`.
    - **Never the journal** (D-134), never integration credentials (D-151), never saved
      places (D-166), never profiles.
    - **Visible and logged.** Turning it on, off, or letting it expire is recorded in the
      account log. The person is emailed when they turn it on (if they have an email). The
      first time each day an admin opens something under support access is logged too, and
      the account page shows who looked and when.
    - **It ends on its own.** A time-limited grant stops at its end time with no job needed;
      the daily sweep then records it as expired.
  - *Existing sharers keep access as a standing grant.* Anyone who shares with admins today
    becomes "until I turn it off", read-only from now on, and is told once (a banner on the
    next web visit, and an email if they have one) what changed and how to turn it off.
  - *What stays admin-only, needing no data access:* creating, deactivating and deleting
    accounts, sending reset links, setting quotas, server settings, merging travellers, and
    the server-wide jobs (Process, Reprocess, Commit, the inbox reader, retention), which run
    for everyone without showing contents in the admin's UI.
  - *Profiles for someone else* (`?for=` on the profile pages) are only for travellers with no
    account. A person with an account sets up their own.
  - The web, the JSON API, MCP and the iOS app follow the same rule; the user payload gains
    `support_until` (null = until turned off).
  - *Amended by D-242 (SPEC-13, proposed):* a person will be able to delete their own
    account; admins keep deleting other accounts. SPEC-13 D-241 (built) adds the export
    of a person's own data, which admins don't get for anyone else.
  - *Amended by D-267:* what an admin may view under support access stays out of the
    admin's own lists.
  - *Kept by D-287 (SPEC-17 §4.2):* a password an admin chose for someone is replaced by its
    owner at their next sign-in, before anything opens.
- **D-267 — Support access stays out of an admin's own lists (YONDER-432; owner,
  2026-12-12).** Amends D-211. In production, another person's captures shared through
  support access sat in the admin's Inbox among the admin's own and muddied it. *"Keep
  them out of the inbox."* (built)
  - *An admin's lists are their own.* The Inbox, its counts and badges, Home, capture
    history, the journal's trip picker, `GET /api/v1/trips`, `GET /api/v1/review`, the
    dashboard API and MCP's `list_trips` and `list_review` show the admin's own trips and
    captures (and the ownerless ones only an admin can clean up), never someone's seen
    only through support access.
  - *Support access still works where it's asked for.* Each of that person's trips and
    captures still opens by link or id, read-only, logged as D-211 says.
    - On the web trips page, an admin gets a **Shared with me for support** toggle,
      off by default and offered only while someone's access is live. Turned on, it adds
      those trips, each marked "Shared for support · view only".
    - The apps pass `GET /api/v1/trips?support=true`. The `admin_own_lists`
      capability says the server works this way.
    - A supported trip's "waiting in Inbox" link (`/inbox?trip=…`, and `?trip=` on the
      API) lists that trip's captures, so an admin helping someone can see what's stuck.
  - Unchanged: what support access may view, that it's read-only, and that the
    server-wide jobs run for everyone (D-211).
- **D-205 — Legacy machine access is retired (YONDER-292; owner, 2026-10-19).** Every
  credential and endpoint that remains is one to defend, so what the built-in ones replaced
  goes.
  - The CLI-minted `typ="api"` JWT (`app.cli mint-api-token`, D-126) is no longer accepted.
    It lasted a year and could only be revoked by a password reset. Personal API tokens
    (`ypat_…`, revocable one at a time) and OAuth replace it.
  - The standalone stdio MCP server in `mcp/` is removed. The built-in `/mcp` has the same
    tools and is reachable by every MCP client Run·dere supports.
  - The n8n Maps form (`capture/maps-n8n/`), retired in v1.2, and the AdventureLog dump
    tool `scripts/dedup_locations.py` from the migration are removed.
  - Supersedes D-126. `/ingest` and its signed keys stay: the Gmail and Calendar add-ons
    use them.
- **D-207 — The public repository is `rundere/rundere-server` (YONDER-286/296; owner,
  2026-10-22).** Amends D-116.
  - **How:** a new repository in the `rundere` organisation, next to `rundere-ios`,
    carrying this repository's full history rewritten with `git filter-repo` from the
    private denylist (every commit and tag, personal data replaced, private files
    dropped, commits under the GitHub noreply identity). It isn't a one-commit snapshot:
    the history is the record of the work. Rewriting this repository in place was
    rejected because GitHub keeps PR diffs, `refs/pull/*`, release notes and Actions
    logs outside git.
  - **The old repository** (`jeeves5454/rundere-server`) stays private as the archive,
    read-only after launch, with a full backup (PRs and releases included) on the
    owner's Forgejo.
  - **The image** is `ghcr.io/rundere/rundere-server`, public from the first public
    release. Earlier images stay private.
  - **Development** moves to the public repository after launch.
  - It's created private and goes public only when the launch checklist passes
    (the maintainer's publishing runbook; `docs/prepublish.md` covers the check).
- **D-206 — Yonder stays as the internal name (YONDER-292; owner, 2026-10-19).** The
  Python package `yonder`, the `TX_*` settings prefix and code names such as the `yonder.*` loggers
  keep the old name. Renaming them would break every self-hoster's environment file for no
  gain to users, who only see Run·dere. The README and AGENTS.md explain the name.
- **D-172 — Next up is the soonest moment, not the soonest item.** Every timed timeline
  activity is one or two moments: its start (`when`) and, when it has one, its end
  (`endWhen`) — a rental is a pick-up and a drop-off, a hotel a check-in and a check-out.
  Home's Next-up card and `/api/v1/dashboard` (`next_activity`) show the soonest moment
  still ahead, so a multi-day booking never holds the card for its whole span; what has
  started and not ended is listed as in progress (`in_progress`), never as the card.
  Times are local wall clock: the app sends its device time as `now`, else the server's
  clock is used. A timed item with no end is a single moment; a date-only item with no
  end is under way for that day; an end date with no time runs to the end of that day;
  at the same minute an end comes before a start. Notes are never next up. Only the
  viewer's own activities count (traveller tags, `app/trips/who.py`).
  `app/trips/nextup.py` is the one implementation. Owner-reported bug, YONDER-177. (proposed)
  *Upcoming (YONDER-250):* the dashboard also returns `upcoming`, the viewer's next moments
  within `window_h` hours (default 48, at most 168) across every trip they can see, at most
  `limit` (default 12, at most 50), soonest first, by the same rule. Its first entry is
  `next_activity`, so the Apple Watch rolls forward through it instead of rebuilding the
  list from one trip's cached snapshot (SPEC-11 §6).
- **D-255 — A trip is over when its last day's timeline is done (YONDER-420; owner,
  2026-11-29).** On a trip's last day, once every item on the viewer's timeline has
  finished — the return flight has landed, the last hotel is checked out of — the trip
  is past: the Trips list moves it to Past ("ended today"), and Home and
  `/api/v1/dashboard` (`next_trip`, `upcoming_count`) move on to the next trip. An
  item finishes at its end (`endWhen`), else at its start; a date-only item runs to
  the end of its day. When nothing on the timeline touches the last day, the dates
  decide, as before: in progress until the end date has passed. Items are read as in
  D-172: wall clock, the viewer's own (traveller tags), notes never count. Before the
  last day the dates alone decide. Choosing a trip to file a capture or a place into
  still goes by dates, so the last day keeps accepting them.
  `nextup.trip_statuses` is the one implementation. Owner-reported bug.
- **D-256 — The trip map (YONDER-413; owner, 2026-11-24 and 2026-11-25).** A Map tab
  draws the timeline from its stored pins: flights as arcs, travel along its line,
  places as pins. It has one toggle per kind (flights, stays, events & activities,
  road trips & travel), saved per person as the kinds hidden, and a side panel for
  items with no date or no pin. Viewers of the trip see it. With no tile server it
  uses a plain background. The apps get `GET /api/v1/trips/{id}/map` and
  `PUT /api/v1/me/trip-map-filters` (capability `trip_map`). §17 has the detail;
  `app/trips/trip_map.py` is the one implementation.
- **D-257 — Surprise me, every day or every week (YONDER-416; owner, 2026-11-25).**
  `ui_theme = random` rotates the person's travel theme each day or each week
  (`users.theme_every`). It's worked out from their account and their own date,
  walks the packages so two periods in a row differ, and never includes Base.
  Capability `theme_surprise`. §15 has the detail. Amends D-240's one per day.
- **D-258 — The server's default theme (owner, 2026-11-25).** An admin chooses
  the theme new accounts start with. Existing accounts keep theirs, and a removed
  theme falls back to it. §15.
- **D-259 — Match my next trip (YONDER-417; owner, 2026-11-25 and 2026-11-29).**
  `ui_theme = next-trip` draws the ongoing or next trip's theme. That's the
  trip's own choice, else the theme the local model proposed from its
  destinations and months (place facts only, made in the background and
  cached), else the person's `theme_fallback`, then the server default.
  Amends D-240: no keyword-matching step. §15.
- **D-186 — How per-user connections are built (YONDER-190/192; accepted by the
  owner 2026-10-12).**
  - *Airports:* the bundled table is mwgg/Airports (MIT, with time zones;
    `resolve/data/airports.json.gz`, rebuilt by `scripts/build_airports.py` each
    release, any missing zone derived with timezonefinder). It answers every
    lookup; an AirTrail connection only adds flown airports the table lacks.
  - *AirTrail is API-only; `TX_AIRTRAIL_DB_URL` is gone.* Run·dere never reads
    AirTrail's database, and there is no sidecar. Requires **AirTrail 3.13+**:
    flights are saved with airport **codes** (AirTrail resolves them against its
    own OurAirports-based table), the airline by its ICAO code — looked up
    through `GET /api/v1/airlines?query=<IATA>` when the person hasn't flown it —
    and the seat as `<USER_ID>`, which AirTrail fills in with the key's owner.
    The key needs `flight.read.own`, `flight.create.own`, `flight.update.own`,
    `flight.delete.own`, `reference_data.read` and `profile.read`; the
    connection test checks the airline lookup and says which scope or version
    is missing. A flight's booking reference goes to AirTrail only as the
    6-character airline record locator (a GDS/Sabre PNR, letters and digits);
    any other reference stays on Run·dere's record, because AirTrail rejects the
    whole flight over a custom field past its limit (seen live, 2026-10-12).
    If AirTrail ever drops this, the fallback is a sidecar in
    AirTrail's stack that Run·dere connects to — never a database URL in Run·dere.
  - *Base URL per user; local hosts only by server config.* Everything is public
    `https` unless an admin lists the host in `TX_INTEGRATION_ALLOWED_HOSTS`
    (env, not a table). The deprecated server-wide URLs' hosts stay trusted
    while their credential is still set, for the one-time migration.
  - *A token is never sent somewhere new:* changing a connection's URL requires
    re-entering its token, and redirects are refused (urllib would carry the
    credential header). Only Run·dere itself (the web session or the app's login
    token) can add, change or remove a connection — connected apps, AI agents
    and API tokens can't (as YONDER-101). The Connections tab has a "How to
    connect" page with the steps and scopes for each.
  - *Whose connection:* a capture uses its owner's. An open capture and auth-off
    mode use the deployment owner's (the user linked to the `self` traveller,
    else the first admin). Only a deployment with no users at all still uses the
    deprecated variables directly. A deactivated user's connections aren't used.
    The `TX_AIRTRAIL_*` / `TX_ADVENTURELOG_*` variables are no longer documented;
    the code reads them only to seed the owner's connections once on upgrade.
  - *RULE-10's "self"* is the capture owner's own traveller (`me` in
    `resolve_travelers`); an open capture falls back to the `self` kind.
  - *Not retroactive:* targets are decided when a capture resolves, so only
    captures processed after someone connects go to that system. Writes skipped
    under D-156 ("admins only") are retried by a later commit once the owner
    connects. (built 4.8)
- **D-187 — Each person's "now" is their own time zone (YONDER-219; owner,
  2026-10-12).** The Travel profile has a time zone (IANA, e.g.
  `Europe/London`) on the person's traveller, set once and independent of home
  profiles, which change over time. Everything date-relative that person sees is
  worked out against their own wall-clock now in that zone: Home (greeting,
  "in N days", Next up, trip cards), the trips list's upcoming/past, the
  Journal's default day, and `/api/v1/dashboard` when the app doesn't send its
  own `now` (the app's device clock still wins, D-172). Two people on one server
  each get their own today. With no zone set, the server clock is used; the
  page offers the browser's detected zone in one click. `app/clock.py` is the
  one implementation. Discovery runs, the PDF and capture stamps keep the
  server clock. (built 4.8)
- **D-210 — A trip item may have no date yet (YONDER-317; owner, 2026-10-23).**
  "No date yet" is a valid, explicit state for every activity type and every way
  an item arrives (`DateTimeLocal.precision: "none"`, never a synthesised date;
  D-06 still holds). It supersedes RULE-31: an undated directions capture is
  extracted and waits in the Inbox with a non-blocking "no travel date yet"
  prompt. Only date-bound writes (AirTrail flights, AdventureLog visits) need a
  date, and they are skipped at commit until one is set. An undated item's
  identity uses its stops or place and its capture, not a date. Display and
  management beyond **Date not set** is later (YONDER-207). See §12.
  *Amended by D-252 (5.1): an undated item is an unscheduled proposal, and
  the group is renamed **Unscheduled** (§16.1).*
- **D-233 — The trip PDF's sections are the downloader's choice (YONDER-311;
  owner, 2026-11-10).** Times, addresses, maps and booking details are on by
  default and each can be left out; the person's own packing list and Discover
  research can be added, topic by topic. An unset flag keeps today's PDF. Addresses are only
  what Run·dere already holds: typed, the street address Photon gave when the
  item was located (kept on the pin and labelled "from the map"), or the bundled
  airport table. Making the PDF looks nothing up; instead the server fills the
  addresses of older pins once after upgrading. See §13.
- **D-234 — Each person sees what changed after an upgrade (YONDER-367; owner,
  2026-11-11).** Hand-written notes ship in the image (`app/release_notes.md`),
  everyone's and admins' apart. They're shown once, on the first page load after
  the version changes, for every version since the person last closed them
  (`users.seen_version`), and on the About page. The apps read and dismiss the
  same notes through the API. See §14.
  - *Amended by D-247 (owner, 2026-11-17):* an empty `seen_version` is read as
    "has seen everything before 5.0.0", not "show only the running version".
- **D-247 — An account upgrading from 4.x is shown the 5.0 notes (owner,
  2026-11-17).** Amends D-234. `users.seen_version` is empty only for accounts
  that predate 5.0 (new accounts start at the running version), so an empty value
  means the person has seen everything before 5.0.0 and the dialog lists every
  version from 5.0.0 up to the running one, newest first, capped at five like
  any other. Someone going straight from 4.x to 5.0.1 therefore sees the 5.0.0
  upgrade notes as well as 5.0.1's. New accounts and everyone with a
  `seen_version` are unchanged. See §14.
- **D-237 — Travel themes (owner, 2026-11-12; Winter added 2026-11-13).** A
  theme is a set of semantic-colour values with a light and a dark mode,
  shipped as a package (`design/themes/<id>/`) and generated into every
  platform, so new themes need no code change. The theme is per account
  (`users.ui_theme`, a manifest-checked string, default `base`); the mode stays
  per device (D-201). Base stays the default; 5.0 ships Desert, Coast, Forest,
  Metro and Winter. Every theme passes the contrast guardrails in CI. See §15.
- **D-238 — The mark inks in `rd-text` in travel themes (owner, 2026-11-12).**
  Amends the logo colour rule for travel themes only; Base is unchanged. See
  §15.
- **D-239 — Each travel theme has a scenery floor (owner, 2026-11-12).** One
  token-coloured landscape at the foot of web pages and at the end of Today,
  empty states and the trip timeline in the apps. Never behind content, not
  animated in 5.0, and switchable per account (`users.scenery`, default on).
  See §15.
  - *Amended by D-246 (owner, 2026-11-14, recorded 2026-11-15):* the apps show
    the floor in compact-height landscape too, as a shorter band, instead of
    hiding it.
- **D-240 — The server resolves the theme (owner, 2026-11-12).** `/me` returns
  `resolved_theme` and `/api/v1/themes` serves the manifest from 5.0. After
  5.0, `ui_theme` may be `random` (Surprise me: one theme per person per day)
  or `next-trip` (Match my next trip: the trip's own theme, else a suggestion
  from its destination, never from its people). See §15.
- **D-244 — Capabilities on `/auth/methods` (owner, 2026-11-14).** The server lists
  what it can do by stable name so a build keeps working across releases. Names
  are added, never renamed. See §15.
- **D-245 — Theme scenes also ship as PNG (owner, 2026-11-14).** `/themes` gives
  each scene at 2x and 3x as PNG so an app that can't draw a fetched SVG can show a
  new theme's scenery. See §15.
- **D-246 — The mobile apps have landscape views (owner, 2026-11-14 and
  2026-11-15).** Portrait and landscape are both supported orientations on iOS
  and Android, on phones as well as tablets, and landscape is a 5.0 deliverable,
  not just allowed. The main screens (Today, Trips and a trip's timeline,
  Capture, Inbox, Notebook and Settings) each get a landscape view that uses the
  width rather than stretching the portrait layout: side-by-side panes and a
  list beside its detail where there is room, wider forms and sheets otherwise.
  Layout follows the window's size class, not the device, so split screen and
  resizable windows get the same views. Nothing may be landscape-only, both
  orientations keep the same features, and rotating never loses what the person
  was typing or where they were. The scenery floor shows in compact-height
  landscape as a shorter band (amends D-239). The API is unaffected. See
  SPEC-4.2 §5 and SPEC-4.3 §4.1.
- **D-252 — Timeline items have firm and proposed times (YONDER-406; owner,
  2026-11-25 and 2026-11-26).** Firm times stay in `values["when"]`/`endWhen`.
  Proposed times are separate columns, one proposal per item and last write
  wins. The status is derived from which times are set. Only an item with a
  firm date counts towards planning (budget, packing, the PDF, the dashboard,
  Discover, the map and external pushes). Viewers never see a proposal.
  - An item added with a time is firm. One with no date is an unscheduled
    proposal, which amends D-210 ("Date not set" becomes "Unscheduled").
  - Date-only hotels get proposed times of 3 PM / 11 AM, seeded once and
    never made firm.
  - A timeline Note is always firm.
  - A recapture keeps a pending proposal.
  See §16.1–16.2.
- **D-253 — Moving and locking (YONDER-209, YONDER-406; owner, 2026-11-25 and
  2026-11-26).** Dragging or "Move to…" writes a proposal. On the main
  timeline an item is placed by day and order: the person's day start (default
  8 AM) on an empty day, otherwise an hour before or after an item. The apps
  may send an exact start, snapped to 30 minutes.
  - Lock one item or lock all, in one action, with Undo.
  - A firm item reaches Unscheduled only by unlocking to a proposal first.
    There's a two-step shortcut that runs both in that order.
  - Dismissing deletes only a pure proposal. Discarding a firm item's proposal
    never deletes the booking.
  - The hour-grid day view is a separate feature, D-261.
  See §16.3–16.5 and §16.7.
- **D-254 — Agents always propose (YONDER-406; owner, 2026-11-25).** The MCP
  tools write times only as proposals, and there's no MCP lock tool; locking is
  a person's decision. See §16.5.
- **D-261 — The day view never changes the day (YONDER-418; owner,
  2026-11-26 and 2026-12-08).** Each day opens an hour grid where a drag
  proposes a time on that day only (`same_day`, 409 otherwise), snapping to 15
  minutes on the web. Multi-day items show on every day they span. See §16.7.
- **D-262 — Skills over MCP, static and the same for everyone (YONDER-419;
  owner, 2026-11-27 and 2026-12-08; approved 2026-12-08).** Every research kit and four guides
  (planning, preferences, packing, saved places) are MCP skills (SEP-2640) and
  zips; only the kits are prompts. No user data, nothing per user. See §18.
- **D-268 — A timeline item can be cancelled without being deleted (YONDER-435;
  owner asked, 2026-12-14, reason added 2026-12-15; details proposed; built).**
  It stays on the timeline, marked, stops counting towards planning and can be
  restored. A person cancels it, with an optional reason and
  no booking email needed; a later email doesn't remove it (amends D-263).
  See §19.1 and §19.5.
- **D-269 — A trip can be cancelled without being deleted (YONDER-436; owner
  asked, 2026-12-14, reason added 2026-12-15; details proposed; built).**
  Everything on it is kept, with an optional reason; it moves to its own Trips
  tab and leaves Home and auto-filing. See §19.2 and §19.5.
- **D-301 — A trip pushed to AdventureLog is private unless the person says
  otherwise (owner, 2026-12-29; built for 5.3).** Before, "Push to AdventureLog" always
  made a public collection, so that it could be linked to from outside. Now "Make
  it public" is a tick beside the button, off by default, that says who could
  see it. Everything pushed later is as public or private as the collection is in
  AdventureLog at that moment, because AdventureLog takes no item that differs
  from its collection; the sync page says which it is. A collection that can't be
  read gets nothing. Collections pushed before keep what they are, and only
  AdventureLog can change them.
