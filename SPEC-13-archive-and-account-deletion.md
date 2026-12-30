# SPEC-13 — The Run·dere archive, and deleting an account

Status: **5.0, built** (written 2026-11-13; YONDER-375 and YONDER-377, under
YONDER-274 and YONDER-273). The exporter (D-241, wave 8b, YONDER-376) and
deletion (D-242, wave 9b, YONDER-378) are both built. §2 and §3 were amended on
2026-11-14 to say what the code does where building it settled a point the
first text left open. Both halves are security-sensitive, so each waited for
the owner's agreement to this spec.

Before 5.0 the only way to take data out of Run·dere is the trip PDF, and the
only way to remove a person is for an admin to deactivate the account, which
keeps every row. D-151 and D-196 already promise that deleting an account
removes its credentials and files, but nothing deletes an account.

This spec has three parts, in the order the work depends on them:

1. **The table-ownership map** (§1): what each of the 70 tables holds, how a
   row is tied to a person, and what export and deletion do with it.
2. **D-241, the Run·dere archive** (§2): a versioned export of a person's own
   data.
3. **D-242, deleting an account** (§3), which amends D-211, and its threat
   model (§4).

5.0 ships the export and the format. Import, and an admin export of the whole
server, are left for 5.x (owner, 2026-11-13). §7 adds import and the trip file, built for 5.3.

## 1. The table-ownership map

### 1.1 Rules the map follows

- **A person's data is found by five kinds of link**, and the map names the
  one each table uses:
  - `owner_id` or `user_id` on the row;
  - `author_id`, `actor_id`, `created_by`, `updated_by` or `fetched_by`: someone
    who touched a row that belongs to a trip or to the server;
  - `traveler_id`: the person's traveller (`users.traveler_id`), an integer
    that is server-wide and shared with trips they don't own (D-204);
  - a parent row (`trip_id`, `item_id`, `template_id`, `expense_id`, …);
  - a folder on disk named after the user id.
- **Ownerless rows belong to nobody.** A NULL `owner_id` or `user_id` is a row
  from before sign-in existed, or from a server with sign-in off. It is in no
  one's archive, and no account deletion touches it. Admins can still see and
  clean up such rows (D-211).
- **A server with sign-in off has no accounts** (`TX_AUTH_REQUIRED=false`,
  D-203), so it offers neither the export nor deletion. Its operator has the
  database.
- **The map is also a registry in code** (`app/ownership.py`, wave 8b). A test
  fails when a table in `Base.metadata` isn't in the registry, and when a
  column named like a person link (the list above) isn't declared. A migration
  that adds a table can't merge until someone has decided what export and
  deletion do with it.

The "Export" and "On deletion" columns are summaries. §2.4 and §3.5 are the
rules.

### 1.2 Account and sign-in (20 tables)

| Table | Holds | Tied to a person by | Export | On deletion |
|---|---|---|---|---|
| `users` | The account: username, email, password hash, SSO subject, flags, and whom it asks to be linked to (`requested_traveler_id`, `requested_household_id`) | `id` | Username, email, sign-in kind, created date, settings. Never the hash, the SSO subject or `token_version` | Deleted, last of all |
| `refresh_tokens` | Hashes of the apps' refresh tokens | `user_id` (database FK) | Never | Deleted |
| `password_reset_tokens` | Hashes of reset links | `user_id` (database FK) | Never | Deleted |
| `oauth_codes` | Hashes of one-time sign-in codes | `user_id` | Never | Deleted |
| `oauth_grants` | A person's consent to a connected app | `user_id` | Never | Deleted |
| `personal_api_tokens` | Hashes of `ypat_…` tokens | `user_id` | Never | Deleted |
| `user_mfa` | The key for a person's second step at sign-in, encrypted (SPEC-17) | `user_id` | Never | Deleted, ciphertext included |
| `mfa_recovery_codes` | Hashes of recovery codes for a lost phone | `user_id` | Never | Deleted |
| `api_keys` | Hashes of ingest keys | `user_id` (nullable) | Never | Deleted. A key that a batch of another owner still points at is revoked and unlinked instead |
| `user_integrations` | AirTrail and AdventureLog connections, with the encrypted credential | `user_id` | Never, nothing from this table (D-151) | Deleted, ciphertext included (D-151) |
| `inbox_addresses` | The person's email-forward token | `user_id` (primary key) | Never: the token is a capability | Deleted |
| `account_events` | Audit log of actions on an account | `user_id` (who it's about), `actor_id` (who did it) | The person's own log: action, time, and whether they or an admin did it | Kept without the person: `user_id` and `detail` cleared. Where they were the actor, `actor_id` cleared |
| `ai_calls` | One row per AI call: feature, model, duration, outcome | `user_id` (nullable) | No. It holds no content, and it's gone after 90 days | Kept: `user_id` cleared. The row still ages out at 90 days |
| `archive_exports` | One row per build of the person's archive (§2.5). The zip is at `<TX_EXPORT_DIR>/<user_id>/<id>.zip` | `user_id`, and the folder | No: bookkeeping for the archive itself | Deleted, with the person's export folder |
| `origins` | Which row of another server a local row came from (SPEC-14 §6.1) | `user_id` | The person's own imports, as `origins` on the rows they made (§2.2). Never a linked copy's | Deleted |
| `households` | A household: its name (SPEC-16, D-280) | Through `household_members` | The name of the person's own household | Stays for the others. Closed when nobody is left who can manage it (SPEC-16 §6) |
| `household_members` | Which household an account is in, and its role | `user_id` (primary key); `manager_by` and `invited_by`: who made them a manager and who let them in (SPEC-17 §3.2) | Their own role and whether the account is managed, never who else is in it | Deleted, and cleared where they made a manager or let someone in. If they were the last manager, the longest-standing member becomes one |
| `account_marks` | Who made, opened and released an account a household's manager made, how sure that is, its waiting sign-in link and an address the manager typed (SPEC-16 §4.1, D-299) | `user_id` (primary key); `made_by`, `entered_by`, `released_by`, `link_by`, and `made_under`, `entered_under`, `released_under` | No: it names other accounts and holds a link's hash. The account log says what was done and when | Deleted. Where they did it to another account, their id is cleared and the mark stays |
| `household_invites` | Invitations, waiting up to 7 days | `created_by`, `user_id` (the account it matched) | No | The ones they sent are cancelled and pass to another manager of that household without the text typed, so a "no" still counts, or are deleted when it has none. One sent to them loses its `user_id` but stays until it expires, as `trip_share_requests` do |
| `account_deletions` | A request to delete an account: who asked, the due date, the per-trip choices (§3.3) | `user_id` (whose account), `requested_by` (who asked) | No. The person sees it on the locked page and in their account log | Kept without the person: `user_id` and the choices cleared, so the mailbox step can be retried (§3.5). In other people's records, an admin who asked or an heir who was named is cleared |
| `linked_trips` | Trips on other servers this person joined (SPEC-14 §6.1): the host's address, the encrypted credential, how refreshing goes, and what the host sent of the person's costs there (D-298), and where the person says they are going (D-297) | `user_id` | Never. The copy of the trip isn't exported either: it is the host's | Deleted with the copy, the people who came with it and their `origins`. The host is told once afterwards; one that can't be reached doesn't hold it up |

### 1.3 The traveller and their profiles (4 tables)

| Table | Holds | Tied to a person by | Export | On deletion |
|---|---|---|---|---|
| `traveler_identities` | A person on trips: name, aliases, nationality, base currency, time zone | `users.traveler_id` points at it; `owner_id` made it (D-265); `household_id` when a household's managers look after them (SPEC-16); `profile_user_id`, `details_user_id`, `homes_user_id`, `packing_user_id`: the account whose own discovery profile, travel details, homes and packing profile it holds (D-294); `brought_by`: who brought them into a household or approved their login (SPEC-17 §3.2) | The person's own row, and the people without a login they made or manage, in `people.json`. Companions appear in trip files as names only | Kept as a guest name when a surviving trip still lists it, with every other field cleared. Otherwise deleted (§3.5). A household's people stay with it, as another manager's (SPEC-16 §6); `brought_by` is cleared |
| `home_profiles` | Homes and home airports, by date | `traveler_id` | Their own, and in `people.json` those of the people without a login they made or manage | Deleted |
| `packing_profiles` | Packing preferences | `traveler_id` | Their own, and in `people.json` those of the people without a login they made or manage | Deleted |
| `discovery_profiles` | Discovery preferences | `traveler_id` | Their own, and in `people.json` those of the people without a login they made or manage | Deleted |

Rows with a NULL `traveler_id` are the server's defaults. They are never
exported and never deleted with an account, except where the account's traveller is the
server's own (`self`), whose pages show them as its (D-294).

### 1.4 Own-only content (10 tables)

Only the person sees these rows today (D-134 and the decisions that follow
it), so each one is exported in full and deleted in full.

| Table | Holds | Tied to a person by | Export | On deletion |
|---|---|---|---|---|
| `journal_entries` | Journal entries | `owner_id` | All, wherever they're attached | Deleted, including entries attached to other people's trips |
| `saved_places` | The places library, with "dismissed" tombstones | `owner_id` | All, dismissed ones marked | Deleted |
| `saved_place_filings` | Which trips a saved place was put on | `owner_id` | With the place | Deleted. The timeline item it made on someone else's trip stays |
| `place_lists` | Lists of saved places | `owner_id` | All | Deleted |
| `place_list_members` | A place in a list | `owner_id` | With the list | Deleted |
| `inventory_items` | What the person owns and packs | `user_id` | All | Deleted |
| `packing_templates` | Their packing templates | `user_id` | All | Deleted |
| `packing_template_items` | A template's lines | Its template | With the template | Deleted |
| `bags` | Their bags | `user_id` | All | Deleted |
| `documents` | Uploaded files (PDF, .ics, .eml). Bytes at `<TX_DOCUMENTS_DIR>/<owner_id>/<sha256>` | `owner_id`, and the folder | The files still stored, plus the list of ones already removed by retention | Rows deleted and the person's whole folder removed (D-153, D-196) |

### 1.5 Trips and what hangs off them (15 tables)

A trip belongs to its owner and is shared with its travellers and viewers
(D-122, D-199). §2.4 says what an archive holds for an owned trip and for a
shared one. §3.4 says which trips an account deletion removes and which it
hands on. "With the trip" below means the row follows its trip either way.

| Table | Holds | Tied to a person by | Export | On deletion |
|---|---|---|---|---|
| `trips` | The trip | `owner_id` | Owned: in full. Shared: a header only | Owned: deleted or handed over (§3.4). Others': untouched |
| `trip_members` | View-only shares | `user_id` (who it's shared with) | No | The person's own shares deleted. Shares of a deleted trip go with the trip. Those made because someone shares with their household (`via_household`, D-300) end when the 7 days start |
| `trip_share_requests` | Requests to share a trip, waiting up to 30 days (D-285) | `requested_by`, `user_id` (the account it matched) | No | The person's own requests deleted. One sent to them loses its `user_id` but stays until it expires, with the username or email its sender typed: removing it would tell the sender there was an account |
| `trip_links` | People on other servers a trip is shared with (SPEC-14 §5.1). Hashes of codes and credentials | `created_by`; `traveler_id` | Never | With a deleted trip: the link ends, and the mark it leaves names neither the trip nor a person. On a trip handed over: a link stays, for the new owner to keep or remove, with `created_by` cleared. Unused invitations are deleted. On any other trip (an admin's, for an ownerless one): the person's unused invitations are deleted, and `created_by` is cleared on the rest |
| `trip_link_edits` | Which link changed which timeline item, and when (SPEC-14 §9). Nothing of what the change said | Its trip; `traveler_id` is who the link was made for | No: bookkeeping | With the trip, or after a year. Until then that person's row stays, as a name, so that no later traveller with the same id is credited |
| `trip_travelers` | The roster | `traveler_id` | As names. Owned: the whole roster. Shared: only the people their exported rows name. With it, the person's own answer on whether their preferences count (D-289), never anyone else's | With the trip. On a surviving trip the row stays, now a guest; it no longer waits for the trip's owner (`awaiting_owner`, SPEC-16 §6), and their answer is cleared |
| `roster_waits` | Someone taken off a trip while their new account waited for its owner (SPEC-16 §6), so that adding them again waits too | `owner_id` (the trip's owner), `traveler_id` | No: it says only that someone has an account | Deleted, the owner's and the traveller's. The new owners of the leaver's trips get a copy first |
| `trip_activities` | Timeline items | Its trip. No author column | Owned: all. Shared: only items logged from the person's own captures | With the trip |
| `trip_activity_travelers` | Who an item is for | `traveler_id` | As names | With the trip |
| `trip_expenses` | Expenses and settle-ups | Its trip; `owner_id` is who entered it; `payer_id` is a traveller | Owned: the ones they can see (D-183), and how many they can't. Shared: the ones they entered | With the trip. On a surviving trip the row stays and `owner_id` is cleared |
| `trip_expense_shares` | Each traveller's part of an expense | `traveler_id` | With the expense | With the expense |
| `trip_expense_comments` | Comments on an expense | `author_id` | Their own comments, as the trip file's `my_comments` | Their comments deleted everywhere |
| `trip_budget_items` | Planned costs | Its trip; `owner_id` is who entered it | Owned: the ones they can see (D-183), and how many they can't. Shared: the ones they entered | With the trip. On a surviving trip: deleted when it was planned only for the leaver, otherwise kept with `owner_id` cleared |
| `trip_budget_travelers` | Who a planned cost is for | `traveler_id` | As names | With the budget item |
| `trip_rates` | The trip's exchange-rate table | Its trip; `fetched_by` | Owned: the rates. Never who fetched them | With the trip. On a surviving trip `fetched_by` is cleared |

### 1.6 Per-person data on a trip (6 tables)

Discover and packing are per person (D-123, migration 0026): each row has a
`trip_id` and a `user_id`, and nobody else on the trip sees it.

| Table | Holds | Tied to a person by | Export | On deletion |
|---|---|---|---|---|
| `discovery_runs` | A research run | `user_id` | No: run bookkeeping | Deleted on every trip |
| `discovery_findings` | A researched topic for a place | `user_id` | Their own, inside the trip file | Deleted on every trip |
| `discovery_items` | Places and events inside a finding | `user_id` | With the finding | Deleted on every trip |
| `discovery_exclusions` | Places they chose not to research | `user_id` | With the trip file | Deleted on every trip |
| `packing_plans` | A packing plan | `user_id` | Their own, inside the trip file | Deleted on every trip |
| `packing_items` | The plan's lines | `user_id` | With the plan | Deleted on every trip |

### 1.7 The capture pipeline (6 tables)

| Table | Holds | Tied to a person by | Export | On deletion |
|---|---|---|---|---|
| `ingest_batches` | A raw capture: the email, page or file reference, or its tombstone (D-196) | `user_id` | No (owner, 2026-11-13: raw captures are short-lived by design) | Deleted outright, tombstones included (§3.5) |
| `travel_items` | An extracted capture and its review state | `owner_id` | Their own that still wait for a decision, in `captures.json`: what was read, never the original (§2.4) | Deleted, including ones filed to other people's trips. The timeline items logged from them stay |
| `item_keys` | Identity keys of a capture | Its item (database FK) | No | Deleted with the item, by an explicit delete |
| `commit_attempts` | The verbatim exchange with AirTrail or AdventureLog for a capture | Its item (database FK) | No | Deleted with the item, by an explicit delete |
| `artifacts` | A content hash, type and size. No owner; no bytes are written | Referenced by batches and items | No | Deleted when no remaining batch or item points at it |
| `inbox_messages` | A hash per handled email, and the outcome | `user_id` (nullable) | No | Deleted |

### 1.8 Server-wide tables (9 tables)

None of these hold a person's data. Four of them record which admin last
touched a row.

| Table | Holds | Tied to a person by | Export | On deletion |
|---|---|---|---|---|
| `source_rules` | Capture routing rules | Nothing | No | Untouched |
| `rule_settings` | Rule modes (D-25) | Nothing | No | Untouched |
| `packing_catalog_items` | The packing catalogue | Nothing | No | Untouched |
| `phrasebook_phrases` | The phrasebook | Nothing | No | Untouched |
| `regional_languages` | The region to language map | Nothing | No | Untouched |
| `server_settings` | Admin settings | `updated_by` | No | `updated_by` cleared |
| `notification_targets` | Where admin alerts go | `created_by` | No | `created_by` cleared |
| `alert_states` | The health of each watched thing | The key `integration:<user id>:<kind>` | No | The person's `integration:` rows deleted |
| `oauth_clients` | Registered client apps | `created_by` | No | `created_by` cleared. Unused self-registered clients are YONDER-309's job |

### 1.9 Outside the database

| Where | Holds | On deletion |
|---|---|---|
| `<TX_DOCUMENTS_DIR>/<user id>/` | The person's files | Folder removed |
| The export folder (§2.5), `<user id>/` | Their archive, for up to 7 days, a file they uploaded to import, for up to an hour of use, and the summary of their last import, for up to 30 days (§7.7) | Folder removed |
| The hoster's mailbox, `Rundere/Captured` | Emails the person forwarded | Moved to Trash, found by Message-ID as the retention job does (D-196). Never expunged |
| The hoster's mailbox, `Rundere/Dropped` | Mail that matched nobody | Left to its 30-day rule |
| The map tile cache | Public map tiles | Untouched: nothing personal |
| The person's own AirTrail or AdventureLog | What Run·dere wrote with their connection | **Not deleted.** It is their account on their own service. The deletion page says so |
| The operator's backups and server logs | Whatever they held on the day | Outside Run·dere's reach. The page and the self-hosting guide say so (§4.3) |

## 2. The Run·dere archive (D-241)

### 2.1 Decision

**D-241 — A person can download their own data as a Run·dere archive: a zip of
JSON files in a versioned, documented format. It holds what they can already
read in the app and nothing else, and never a credential.** (YONDER-274,
YONDER-375; owner, 2026-11-13.)

- **Whose data.** A person exports their own account. Nobody exports someone
  else's: an admin has no export of another person's data (D-211), and there
  is no whole-server export in 5.0 (`pg_dump` is the server backup).
- **Never wider than the app.** The exporter reads through `app/scope.py`. If
  the app wouldn't show a row to this person, the archive doesn't hold it.
  Shared trips are held to a narrower rule still (§2.4).
- **Never a credential** (D-151). No password hash, token, token hash, API
  key, integration credential or its hint, forwarding address, SSO subject or
  OAuth data. Nothing from the eleven tables §1.2 marks "Never", or from
  `trip_links` (§1.5).
- **Web only, behind a fresh sign-in.** The pages live under Account in the
  browser. There is no `/api/v1` endpoint, no MCP tool, and a personal API
  token or OAuth token can't start or download an export. The apps link to
  the web page (owner, 2026-11-13).
- **Built in the background, kept 7 days**, then deleted. The zip has no
  password; the download asks the person to confirm who they are (§2.5).
- **Export and format only.** Format 1 is written so an importer can be built
  on it, and import comes in 5.x.

### 2.2 The format

An archive is a `.zip` named `rundere-archive-<username>-<YYYYMMDD>.zip`:

```
manifest.json
README.txt
profile/account.json
profile/traveller.json
profile/discovery.json
profile/packing.json
people.json
trips/<trip id>.json            one per trip
places.json
journal.json
captures.json
documents/index.json
documents/<sha256>.<pdf|ics|eml>
```

- **`manifest.json`** names the format and lists everything else:

  | Field | |
  |---|---|
  | `format` | Always `rundere-archive` |
  | `format_version` | `1` |
  | `server_version` | The Run·dere version that wrote it |
  | `server_id` | The server that wrote it (D-284). Missing before 5.3 |
  | `exported_at` | UTC instant |
  | `username` | Whose archive it is |
  | `files` | One entry per file: `path`, `section`, `sha256`, `bytes`, and `count` for JSON sections |
  | `not_included` | Fixed, plain-word list of what an archive never holds (§2.6), so a reader isn't left guessing |

- **`README.txt`** says the same in plain words for someone who opens the zip.
- **JSON conventions.** UTF-8. Instants are UTC and end in `Z` (D-224). Dates
  are `YYYY-MM-DD`. Money is a decimal string with its currency, as stored
  (SPEC-10). A missing value is `null`, never an empty string standing in for
  it.
- **Ids stay as they are.** A trip, place, list, entry or document keeps its
  server id, so links inside the archive (a journal entry's `trip_id`, a
  filing's `place_id`) resolve within it. An importer issues new ids and
  rewrites those links.
- **`origins`** (missing before 5.3) is on every row an import can recognise: the
  person themself, a trip they own and its items, travellers, people, places, lists, journal
  entries, captures, files, and packing inventory, templates and bags. It lists where the
  row was before it was imported here, as `server_id` and `id`, 50 at most, so it can be
  recognised on a server it left (§7.4). An empty `server_id` is an archive from before 5.3.
  A person's `id` is a hash of their name. It holds only what this person's own imports
  recorded. It is empty on a trip shared with them, and a trip file (§7.6) never has it.
- **Other people are names.** Each trip file has its own `travellers` list of
  `{ref, name, is_me, person, on_trip, origins}`; expenses, shares and "who it's for" point at
  a `ref`. `person` (`p1`, `p2`…) is the same for one person in every file of the
  archive, `people.json` included, so an import can tell two people with one name
  apart. It is numbered per archive and says nothing outside it. `on_trip` is false
  for someone who left the trip but still has a cost on it. Both are missing before 5.3.
  An archive never holds another person's user id, username, email, traveller
  id, nationality or profile. For an owned trip the list is the whole roster.
  For a shared trip it holds only the people the exported rows refer to: the
  roster is the owner's to export.
- **File names are generated.** A document is stored under its sha256 and its
  detected type. The name the person uploaded it with is a field in
  `documents/index.json` and is never used as a path, so a crafted filename
  can't write outside the folder the zip is opened into.

### 2.3 Versioning

- **Adding** a field, a file or a section keeps `format_version`. A reader
  must ignore what it doesn't know.
- **Removing** a field, or changing what one means, raises `format_version`.
- The importer (§7, proposed) reads the current version and every older one, through
  an upgrade step per version (D-275).
- **The schemas are the contract.** Each JSON file has a JSON Schema in
  `schemas/archive/v1/` (`manifest`, `account`, `traveller`, `people`, `discovery`,
  `packing`, `trip`, `places`, `journal`, `captures`, `documents`). They are strict
  (`additionalProperties: false`), so adding a field means editing a schema in
  the same PR, where a reviewer sees it.
- **CI holds the line.** A test exports the demo seed's account and validates
  every file against the schemas, and checks every checksum in the manifest.
  The format can't drift without a failing test.
- **Writers are allow-lists.** Each section writer names the fields it emits.
  A new column is not exported until it is added to the writer and the
  schema. No writer serialises a model row wholesale.

The schema files landed with the exporter (wave 8b), written from the field
lists in §2.4 and checked against real output there.

### 2.4 What each section holds

**`profile/account.json`**: username, email, sign-in kind (local, SSO or
proxy), when the account was made, whether it is an admin, the support-access
setting (D-211), the theme and scenery choice (D-237, D-239) and how often
Surprise me changes (D-257) and Match my next trip's fallback (D-259), the trip-map
kinds they turned off (D-256), their household's name, their role in it and whether
its managers look after the account (SPEC-16, or null; missing before 5.3), and the
person's own account log (action, time, and "you", "an admin", "a household manager"
or "the server"). The log's `detail` column is left out, because it can name other
rows.

**`profile/traveller.json`**: the person's traveller (name, aliases,
nationality, base currency, time zone, notes) and their homes and home
airports with their dates. An account whose login was unlinked still gets what is marked
as its own (D-294), here and in the next two files: `name` is then `null`, as it may be
about someone else by now, and where it left things on several travellers, all the homes
and the latest of each other part are in it. Once linked to another traveller, the archive
holds that one's and nothing of an earlier one's.

**`profile/discovery.json`**: the Discovery profile's values.

**`profile/packing.json`**: the packing profile's values, the inventory, the
packing templates with their lines, and the bags.

**`people.json`** (missing before 5.3): the people without a login whom the person
looks after as a household's manager, or made themself and no household has (D-265,
SPEC-16 §8). For each: what `traveller.json` holds, whether they are in the household, and
the values of their Discovery and packing profiles. Discovery preferences someone entered
themself while they had an account are left out (D-289), as they are from everyone's
screen. Nobody with an account is in it, nor a
trip's placeholder guests, and a member who isn't a manager gets none of the household's.
What an account since unlinked entered as its own is left empty, here and in the
`profile/` files of another account linked there (D-294).

**`trips/<id>.json`**, for a trip the person **owns** (`trips.owner_id`):

- the trip: name, dates, notes, expense currency, where it came from;
- whether the trip or an item is cancelled (D-268, D-269): when, the reason, and who as
  "me" or "someone else";
- the roster, as names;
- the whole timeline: each item's type, start, `values`, located points, who
  it's for, and whether it came from a capture;
- costs: the expenses and settle-ups this person can see, with their shares,
  and the planned costs they can see (both D-183), the rates used, and their
  own comments;
- `hidden_costs`: how many expenses and planned costs on the trip they can't see, as two
  numbers with no amounts or names (missing before 5.3). It is null on a shared trip,
  where even the number would be about other people;
- their own Discover findings and items, and excluded places;
- their own packing plan and its lines;
- `my_preferences`: their own answer on whether their preferences count on the trip
  (D-289; on a shared trip too; missing before 5.3).

It does not hold the other travellers' Discover, packing, journals, files or
planned costs, nor an expense the app hides from the owner (one they aren't on
and didn't enter, D-183), because the owner can't see those in the app either
(§2.1).

**Comments** are a list of their own, `my_comments`, in the trip file, each
with the `expense_id` it is about. They aren't nested under the expenses,
because on a shared trip a person can comment on an expense someone else
entered, and that expense isn't in their archive. Such a comment's
`expense_id` is the one link in an archive that can point at something
outside it.

For a trip **shared with** the person (a traveller or a viewer on it), the
file is marked `"shared_with_me": true` and holds only what they added
(owner, 2026-11-13):

- a header: the trip's name and dates, whether it's cancelled, and their role (D-199).
  A cancellation reason someone else typed is left out, on the trip and on its items;
- timeline items logged from their own captures;
- expenses and planned costs they entered, and their own comments;
- their own Discover and packing for the trip.

Hand-made timeline items on a shared trip are left out, whoever typed them:
`trip_activities` has no author column, so the exporter can't tell. The trip
PDF remains the way to take a copy of a shared timeline. A trip the person can
see only through support access (D-211) is not in their archive at all.

An **ownerless trip** (§1.1) is in nobody's archive, even for a traveller on
it, so that person's own Discover and packing for it are not exported either.
This only arises with data from before sign-in existed; giving the trip an
owner brings it into that owner's archive.

**`places.json`**: saved places (dismissed ones included and marked, so a
later import doesn't bring them back, D-169), lists, which places are in
which list, and which trips each place was filed to.

**`journal.json`**: every entry of theirs: the date it's about, when and in
which zone it was written, the text, values, place, and the trip it's attached
to. Other people's entries are never included (D-134).

**`captures.json`** (missing before 5.3): what was read from each of their captures that
still needs a decision, so not the logged, the ignored, or a repeat of a logged one.

| Leaves | Stays |
|---|---|
| The booking as read (the payload the Inbox shows), and which fields they corrected | The email, page or file it was read from |
| Where it came in (email, calendar, web…), when, and the document's own date | Message and thread ids, and the key that sent it |
| Travel dates they typed when capturing a map link | The rest of what the capturing app sent |
| Which trip it is filed to, and which captures came from one document | The match with AirTrail and AdventureLog, and any write to them |
| Why it needs a look, as fixed codes | The AI's failed attempts, which can quote the email |

An approval stays too: approving here says nothing about another server. A capture nothing
could be read from has only its original, so those are a number, `not_read`.

**`documents/`**: every file of theirs that is still stored, and an index of
all of them: id, original name, type, size, sha256, trip, upload date, the
date retention will remove it, and for files already removed, when (D-196).

### 2.5 Building and downloading

- **Start.** Account › Export my data shows what the archive will hold and a
  "Build my archive" button. One build per person at a time, one build on the
  server at a time, and at most three per person in any 24 hours, counted from
  the rows (failed builds included) so a restart doesn't reset it. Starting a
  build needs the web session but not the fresh confirmation: the file can't
  leave without one.
- **The job is a durable row**, like a Discovery run (D-63), not an entry in
  the in-memory job list: a new `archive_exports` table (id, user, status,
  requested and finished times, expiry, size, sha256, format version, and an
  error's class name only). Its states are `building`, `ready`, `failed`,
  `replaced` (a newer build took its place) and `expired`. A build orphaned by
  a restart is marked failed the next time someone looks. The table joins the
  map (§1.2): it is not exported, and it is deleted with the account.
- **One server process.** Which builds are running is known to the process
  running them, as for Discovery runs (D-63), and the image runs one process.
  With several, a process that isn't running a build would take it for
  orphaned and mark it failed; no half-written archive results, but that
  setup isn't supported.
- **Where the zip lives.** `TX_EXPORT_DIR`, default `<TX_ARTIFACTS_DIR>/exports`,
  at `<dir>/<user id>/<export id>.zip`, readable by the server's user only.
  It is never under a web root and is served only by the download route. A
  new build replaces the person's previous archive.
- **Room.** A build is refused when the folder lacks free space for the
  person's stored files plus a margin. Nothing is deleted to make room.
- **When it's ready** the Account page says so, and the person is emailed if
  they have an address and SMTP is set up. The email links to the Account
  page, never to the file.
- **Download** needs a signed-in web session **and** a fresh confirmation of
  who they are, at most 10 minutes old (§3.2 defines it, and deletion uses the
  same helper). The response is `Content-Disposition: attachment`,
  `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`. Someone
  else's export id answers 404.
- **The web only.** A request carrying a bearer credential (a personal API
  token, an OAuth or app token) is refused with 403 on the export and confirm
  routes. With sign-in off the pages don't exist (404, §1.1).
- **After 7 days** the daily retention job deletes the file and marks the row
  expired. The page shows the date.
- **The demo server** has no export page (404, D-198).
- **The account log** records each build when it is started
  (`export_built`, so a build someone else started shows even if it fails) and
  each download (`export_downloaded`).

### 2.6 Left out of format 1 on purpose

- **Raw captures** (owner, 2026-11-13) and everything in the capture
  pipeline but what was read from the captures still waiting in review (§2.4): not
  the verbatim exchanges with AirTrail or AdventureLog, nor ignored captures. What
  a logged capture produced is in the trip files as timeline items.
- **Credentials and sign-in data** (§2.1).
- **The AI call log** and Discovery run bookkeeping: no content, short-lived.
- **Server-wide data**: the catalogue, phrasebook, rules and settings.
- **Sharing lists**: who a trip is shared with means nothing on another
  server and names other accounts.
- **Copies linked from another server** (SPEC-14). Their owner's archive has them. The person's own
  Discover and packing for such a trip (D-297) isn't in an archive either: it is about a trip that
  isn't there. The archive's README and the question before leaving the trip say so.
- **Anything in AirTrail or AdventureLog.** Those services have their own
  exports.

## 3. Deleting an account (D-242)

### 3.1 Decision

**D-242 — A person can delete their own account. The account is locked at
once and its data is deleted 7 days later; signing in during those days offers
to cancel. Admins delete other accounts through the same service.** It amends
D-211, which made deleting accounts admin-only. (YONDER-273, YONDER-377;
owner, 2026-11-13.)

- **Self-service**, under Account › Delete my account, in the browser. As
  with the export there is no `/api/v1` endpoint and no MCP tool. The apps'
  "Delete account" entry opens the server's page (owner, 2026-11-13; §3.7).
- **Locked at once, deleted after 7 days.** The 7 days are fixed; there is no
  setting.
- **A trip the person owns that other people are on** must be handed to one of
  them or marked for deletion before the request is accepted (§3.4).
- **Their name stays on other people's trips**, as a guest with no account
  behind it. Those timelines still say who flew.
- **Audit and AI-call rows stay, without the person** (§1.2).
- **Deleting on Run·dere never touches the SSO provider.** Someone who signs
  in through SSO afterwards gets a new, empty account, as any first-time SSO
  user does. Behind a trusted proxy header the same happens on their next
  visit.
- **Emails** go out when deletion is requested, cancelled and finished, when
  the account has an address and SMTP is set up.
- **Guards.** The last active admin can't delete their own account, and no
  deletion may leave the server without an active admin. The guard applies on
  every path that can remove or lock an admin: the web role and active
  switches, the deletion request and purge, and the command line's
  `make-admin --revoke` (which takes `--force` for an operator who means it).
  The demo server offers no deletion (404, D-198).

D-211's list of admin-only actions changes in one word: admins still create
and deactivate accounts and can delete **other** accounts; deleting your own
is yours.

### 3.2 Confirming who you are

Export download and the deletion request both need a **fresh confirmation**,
one helper used by both:

- **Local account:** the password, typed on the page.
- **SSO account:** a round trip to the provider that asks it to sign the
  person in again (`prompt=login`, `max_age=0`). Where the provider returns
  `auth_time`, it must be recent; a provider that ignores the request still
  has to complete the round trip.
- **Trusted proxy header:** Run·dere can't re-authenticate; the proxy is the
  authenticator. The person types their username, and the page says the proxy
  is what protects this step.

A confirmation lasts 10 minutes, is bound to the user and their
`token_version`, and is held in a signed, http-only cookie. It grants nothing
by itself. After confirming, the person is sent only to one of a fixed list
of Account pages, and when the provider's round trip fails the page shows one
of a fixed set of messages, chosen by a code: nothing from the address bar
steers the redirect or is put on the page.

### 3.3 The request and the grace period

**The page** lists, in plain words, what will be deleted and what stays (§3.5
and §1.9, including that AirTrail, AdventureLog and the operator's backups
are out of reach). It offers "Export my data first" (§2). It lists the trips
that need a choice (§3.4). To submit, the person confirms who they are (§3.2)
and types their username.

**On submit:**

- Every session, refresh token, personal API token and OAuth grant ends, as
  "sign out everywhere" does (`authn.end_sessions`). Cancelling doesn't bring
  them back: the person signs in to the apps again and makes new API tokens.
  The page says so before they confirm.
- Support access is switched off.
- The request, the due date and the per-trip choices are stored. The account
  log records it.
- The person is emailed. People on a trip that is marked for deletion or
  hand-over are emailed what will happen and when (§3.4).

**During the 7 days the account is locked:**

- Signing in on the web reaches one page only: the due date, "Cancel
  deletion", and the export (build and download). Every other page redirects
  there.
- The API issues no tokens for the account. A sign-in attempt answers 403
  with `{"detail": …, "deletion_pending": true}`, so the apps can say why and
  link to the page. It says so only once the password is right, so it tells a
  stranger nothing; a refresh with one of the account's own refresh tokens
  gets the same answer. The server's own OAuth sign-in, which the apps use,
  sends the browser to the page instead of issuing a code, and its token
  endpoint answers `invalid_grant` with `"deletion_pending": true`. A web
  session that calls `/api/` gets the same 403.
- Ingest keys are refused. Mail to the person's forward address is dropped
  with its own outcome and sits in `Rundere/Dropped` for the usual 30 days,
  so it can be forwarded again after a cancel.
- Nothing about the account's data changes. Other people still see the trips
  they shared with it, and its traveller on their rosters.

**Cancel** is one click for the signed-in person. It clears the request,
emails them, and tells the people who were warned about a trip.

**No "delete now" on the web.** Deleting at once would undo what the 7 days
are for: someone who gets hold of a password could delete everything before
the owner reads the email. The operator can skip the wait from the command
line (§3.6).

### 3.4 Trips

Which trips are "shared" for this purpose: a trip the person owns that has
another **account** on it, either a traveller with a login or a view-only
share. A guest with no login doesn't count, because there's no one to hand the
trip to. Nor does someone who sees it only because the person shares new trips with their
household (D-300): that ends with the request, and a household never owns a trip (D-280).

| The trip | What happens |
|---|---|
| Owned, nobody else with an account on it | Deleted with the account (`purge_trip`) |
| Owned, other accounts on it | The person chooses, per trip: **hand it to** one of those people, or **delete it**. The request isn't accepted until every such trip has a choice |
| Someone else's, the person is a traveller on it | The trip is untouched. Their roster row stays and their traveller becomes a guest. Their own Discover, packing, journal entries, files and captures for it are deleted |
| Someone else's, shared with them view-only | Their share is deleted |

- **Choices are applied when the account is deleted**, not when they're made,
  so cancelling undoes everything.
- **Notice.** When the request is made, the people on a trip marked "delete"
  are emailed that it will be deleted on the due date, and the person a trip
  is handed to is emailed that it will become theirs. They can't veto either.
  The 7 days are their time to take a PDF or ask the owner to hand it over
  instead.
- **Hand-over** sets `trips.owner_id` to the new owner. The trip's shared
  content stays: timeline, roster, expenses, planned costs, rates. The
  leaver's per-person data on it is deleted like on any other trip.
- **What changed during the 7 days.** Other people can still edit a locked
  account's trips. So the purge decides again when it runs:
  - A trip marked "hand to X", where X no longer has an account or is no
    longer on the trip, goes to another account on it: travellers with a
    login first, then view-only shares, the longest-standing account first.
    An account that can't use the trip that day (deactivated, or itself
    waiting to be deleted) comes after every account that can.
  - A view-only share that becomes the owner loses its share row: an owner
    needs none.
  - A trip with **no recorded choice** that now has another account on it is
    handed over by the same rule. It is never deleted by default.
  - A trip marked "delete" is deleted.
  - A trip is never left ownerless. An ownerless trip is visible to admins
    (D-211), which would hand people's data to the admin by accident.

### 3.5 What is deleted

One service, `app/account_purge.py`, does the deletion, for self-service and
for admins. It is driven by the registry of §1.1, and these rules hold:

- **Every statement is keyed to the leaver.** A delete or update filters by
  the leaver's user id, their traveller id, or ids read from their own rows
  (their trips, items, templates, expenses). The account purge never runs a
  general orphan sweep (`purge_orphans`), which would touch other people's
  rows.
- **Order.** Trips first (§3.4), each through the existing `purge_trip`. Then
  per-person trip data, own-only content, the capture pipeline, the household
  (SPEC-16 §6, so its people without a login pass to another manager first), the profiles
  and traveller, the sign-in rows, the unlinking of §1.2 and §1.8, and the
  `users` row last.
- **No reliance on cascades.** A few tables have database foreign keys
  (`refresh_tokens`, `password_reset_tokens`, `item_keys`, `commit_attempts`,
  `ingest_batches.api_key_id`, `ingest_batches.artifact_sha256`,
  `travel_items.batch_id`, `travel_items.artifact_sha256`,
  `trip_travelers.trip_id`, `trip_activities.trip_id`). SQLite in the tests
  doesn't enforce them, so children are deleted explicitly, in an order that
  also satisfies Postgres.
- **One transaction for the rows.** Files can't be rolled back, so the
  folders (§1.9) are removed after the commit. The daily job also removes any
  documents or export folder whose user no longer exists, which finishes a
  removal that failed.
- **Safe to run again.** Because the `users` row goes last, a purge that
  stops halfway leaves a pending account, and the next daily run finishes it.
- **Checked again when it runs.** The daily step reads the due accounts
  first and purges them one at a time, so each purge re-reads the account
  inside its own transaction, under a row lock, and stops unless the account
  still has a pending request whose date has come. A cancel takes the same
  lock, so a cancel and a purge of one account never interleave. Only the
  operator's `--now` skips the check (§3.6).
- **One purge at a time on the whole server.** Two accounts deleted at the same
  moment would hand trips and people to each other. The second waits for the
  first to commit, before it reads anything.
- **Guards count under a lock.** The last-admin guard (§3.1) locks the admin
  rows before it counts them, in the request, the purge and the admin's role
  and active switches, so two changes at once can't both pass it. Postgres
  (production) enforces the locks; SQLite ignores them, which narrows the
  window there but doesn't close it.
- **Captures leave no tombstone.** D-196 keeps a purged capture's hash,
  subject and sender so its owner can see what it was. With no owner there is
  nobody to show it to, and a subject and sender are personal data. The batch
  rows are deleted. This is the one place an account deletion goes further
  than retention does.
- **The mailbox.** The leaver's emails in `Rundere/Captured` are moved to
  Trash by Message-ID. If the mailbox can't be reached, the Message-IDs alone
  (no user id) are kept on the deletion record and the daily job retries;
  after 30 days it stops and logs a count.
- **The traveller.**
  - If a surviving trip lists the leaver's traveller (someone else's trip, or
    one handed over), the row stays as a guest: the display name is kept, and
    aliases, nationality, base currency, time zone, notes and the AirTrail id
    are cleared. Their homes and profiles are deleted.
  - Otherwise the row is deleted with its homes and profiles.
  - Guests who were only on the leaver's deleted trips, are on no other trip
    and are linked to no account are deleted too, unless they belong to another
    account that still exists or are in a household (SPEC-16 §6).
  - *Since D-265 (5.1) a traveller has an owner (`owner_id`).* A guest the
    leaver owned that a surviving trip still lists passes to the owner of the
    earliest such trip, or to nobody (admins only), as a name only: aliases, travel
    details, homes and profiles the leaver entered are deleted (SPEC-16). "Name (2)" when
    that owner has someone by the name. One that nothing lists and
    no other account is goes, with its profiles. A guest nobody owns and nobody
    put on a trip is left alone. *(build)* So is a person of a household the leaver was passed
    but could never open, when it closes with them: the operator can give them to an account
    (SPEC-17 §3.2).
  - A traveller someone made that is another account's goes to that account, not to a
    trip's owner (D-294).
  - Homes, travel details, packing and discovery profiles the leaver kept on a traveller
    they are no longer linked to are deleted too, and their marks cleared (D-294). The
    traveller goes with them when nothing is left on it, it has no owner and no trip lists
    it. What another unlinked account kept isn't deleted with this one, on the leaver's own
    traveller either: that then stays, with no owner.
  - A kept guest name stays unique for its owner (D-265). If the same person
    comes back, they pick a new traveller name, or an admin links the new
    account to the old name, which is audited as it is today.
- **Nothing is left pointing at the account.** After a purge the leaver's
  user id appears in no column of any table, JSON columns included. A test
  scans the whole database for it (§4.4).
- **The account log** gets one row, tied to no user: an account was deleted,
  when, and whether by the person or by which admin.
- **The "finished" email** is sent to the address read before the purge
  started. If it can't be sent it isn't retried, because the address is gone.

### 3.6 Admins and the operator

- **Deleting another account** is on the Users page: the admin types the
  account's username to confirm. It follows the same path: locked at once,
  deleted after 7 days, the person emailed.
  - Web only, as for your own: the request and the cancel take a web session
    (or the trusted proxy), never an app's access token, even one sent as the
    session cookie (§3.7).
  - The admin makes the same fresh confirmation of who they are (§3.2) before
    the request (owner, 2026-11-16). Cancelling needs none: it deletes
    nothing.
  - The person can't cancel an admin's deletion; an admin can.
  - Unless the account was also deactivated, the person can still sign in to
    the locked page and take their export.
  - The admin sees counts only ("3 trips pass to other travellers, 5 are
    deleted"), never trip names, and makes no per-trip choice: an admin can't
    see the trips (D-211). Every trip with another account on it is handed
    over by the rule of §3.4; the rest are deleted.
  - The admin gets no export of the person's data.
- **A manager of a household** can ask for the deletion of an account they manage (SPEC-16 §4.1,
  D-299), on the Household page, in the same way: a fresh confirmation, the username typed, 7 days.
  The emails, the locked page and the log say that a manager asked. A manager of that household or
  an admin can cancel it; the person can once the account is released. At most 2 requests a day for one account. The one row that stays says
  "by a household manager", and not who.
- **The command line**, for the operator: `python -m app.cli delete-account
  <username>`, with `--dry-run` (counts per table, changes nothing) and
  `--now` (skip the 7 days). Whoever has a shell on the server has the
  database anyway, so `--now` gives away nothing new. It is also the way out
  for an account whose owner can't sign in.
- **A deactivated account** can be deleted by an admin like any other.

### 3.7 The apps and the stores

The apps add one entry each, "Delete account" (and "Export my data"), under
their account settings. It opens `<server>/account/delete` (or
`/account/export`) in the system browser, where the person signs in. That
sign-in is useful in itself: an app token can't delete an account.

Checked against the stores' own pages on 2026-11-13 (Q-A2):

- **Apple** (guideline 5.1.1(v), "Offering account deletion in your app"):
  an app that supports account creation must let people *start* deletion in
  the app, and may send them to a website to finish, provided it links
  "directly to the page" where that happens. Confirmation steps are allowed.
  A process that takes time is acceptable when the person is told how long
  and gets a confirmation when it's done; the due date on the page and the
  two emails are that. The entry must be easy to find in account settings.
- **Google Play** ("Understanding Google Play's app account deletion
  requirements"): an app that lets people create accounts must offer an
  in-app path, which may be a link to a web page, **and** a web link in the
  Play Console that works without the app installed. Deactivating isn't
  deleting, and the retention practices must be stated.
- **So a direct link is enough for both**, with one extra piece for Google:
  the Play Console field needs a single URL, and Run·dere servers are
  self-hosted, so there isn't one. A page on rundere.app, "Delete your
  Run·dere account", will explain that accounts live on the server the person
  signed in to, give the path (`/account/delete`), say to contact that
  server's operator if they can't sign in, and state what is kept (§1.9). It
  belongs to wave 10 with the privacy page. Whether a Play reviewer accepts a
  page that points to someone else's server is the residual risk (§5, point 8).

App contract changes (wave 9c): the two fixed paths, and the sign-in
response's `deletion_pending`.

## 4. Threat model

Two questions, as YONDER-377 puts them: what could leak, and what could be
deleted by mistake.

### 4.1 What could leak through the archive

The archive is the most sensitive file Run·dere makes: a person's whole
record in one download.

| Threat | Answer |
|---|---|
| A stolen web session downloads the archive | The download needs a fresh confirmation (§3.2). The session alone isn't enough |
| A stolen API token, OAuth token or MCP client exports the data | There is no API or MCP path. Export is web-session only |
| A download link is forwarded or leaks from an email or a log | The link carries no token. It works only inside the person's own confirmed session. Emails link to the Account page |
| Someone guesses another person's export id | Random ids, and a 404 for anything that isn't yours |
| The zip is read on the server's disk or from a backup | The file is readable by the server's user only and is deleted after 7 days. The self-hosting guide will say to keep the export folder out of backups. Like D-151, this is in-app policy: whoever runs the server can read the database anyway |
| The archive holds a credential | Allow-list writers (§2.3), and nothing from the "Never" tables. A test builds an archive for an account that has every kind of credential and asserts that no stored hash, ciphertext, hint or token appears anywhere in the bytes |
| The archive holds someone else's data | The exporter reads through `app/scope.py`, shared trips are narrowed further, and other people are names. A two-user test asserts that the second person's journal, files, Discover, packing, hidden planned costs, email and ids are absent |
| A crafted filename escapes the folder the zip is opened in | Paths inside the zip are generated (§2.2) |
| An admin exports someone | No admin export exists (D-211) |
| Builds are used to fill the disk or stall the server | One build per person and per server at a time, three a day, a free-space check, one archive kept per person |
| The browser or a proxy caches the file | `Cache-Control: no-store`, attachment, nosniff |

### 4.2 What could be deleted by mistake, or by someone else

| Threat | Answer |
|---|---|
| A forged request from another site | Writes are same-origin only (the existing `same_origin_writes` guard and the SameSite cookie), and the request needs a fresh confirmation and the typed username |
| A stolen session | The fresh confirmation (§3.2) |
| A stolen password | The 7 days and the email: the owner sees it and cancels. This is why there is no "delete now" on the web (§3.3). On a server without SMTP there is no email, so the grace period is the only protection. The page says so |
| A stolen API token or a prompt-injected agent | No API or MCP path |
| An admin deletes the wrong account, or a compromised admin deletes people | The typed username, the 7 days, the email to the person, an audit row naming the admin, and a web UI that can't shorten the wait |
| The last admin deletes themselves and locks the server | Refused (§3.1) |
| **The purge deletes or changes another person's rows** | The largest risk. Every statement is keyed to the leaver (§3.5); no orphan sweep; the registry is complete by test; and the survivor test of §4.4 |
| A trip other people rely on disappears | It is deleted only when its owner chose that, and the people on it had 7 days' notice. With no recorded choice it is handed over, never deleted (§3.4) |
| A trip ends up ownerless and so visible to admins | The purge never leaves one (§3.4) |
| The roster changed during the 7 days | The purge decides again when it runs (§3.4) |
| A purge stops halfway | It can be run again, and the `users` row goes last (§3.5) |
| A new table is added later and the purge doesn't know it | The registry test fails the build (§1.1) |

### 4.3 What a deletion leaves behind

Stated on the page, in the docs and on the rundere.app privacy page:

- The person's **name on other people's trips**, and what was logged from
  their bookings onto shared timelines (a flight item may carry passenger
  names in its values). By design (owner, 2026-11-13).
- **Expenses they entered on surviving trips**, with no link to them. The
  group's balances depend on those rows.
- **Counts**: account-log and AI-call rows with no user.
- **Their own AirTrail and AdventureLog**, which Run·dere doesn't reach into.
- **The operator's backups**, until they rotate, and **server logs**, which
  never hold content but can hold a username or an id in a request path.
- **Mail already sent**, and mail in the hoster's Trash until the provider
  empties it.
- **The username is free again.** Someone else can register it. Shares are by
  account id, so the newcomer inherits no access, but people might take them
  for the old account. Registration is closed by default and accounts are
  normally made by an admin; holding deleted usernames back would mean
  keeping a record of them, so this spec doesn't.
- **A capture chain.** If a later capture of someone else's could ever point
  at the leaver's item (`revision.prior_item_id`), that link must be cleared.
  Captures are per owner, so it shouldn't happen; wave 9b verifies it.

### 4.4 Tests the build must have

Wave 9b can't merge without these, and the adversarial review goes looking for
what they miss:

1. **The survivor test.** Two accounts with a full set of data each, sharing
   trips in every arrangement of §3.4. Delete one. Every row of the other,
   in every table, is byte-for-byte unchanged, except the changes this spec
   lists: the `trip_members` rows, the cleared `owner_id`, `author_id` and
   `fetched_by` values, the handed-over `trips.owner_id`, and the traveller
   turned guest. A trip the leaver chose to delete goes through `purge_trip`
   like any deleted trip, so on that trip only the other person also loses
   what a trip delete always removes (their Discover, packing and files for
   it, and their expenses on it) and their captures and journal entries lose
   the trip link. As built, the test compares the whole database before and
   after, and every row that went or changed must be the leaver's or on this
   list.
2. **The id scan.** After the purge, the leaver's user id is in no column of
   any table, JSON included, and in no folder name on disk.
3. **Registry completeness** (§1.1), for tables and for person-link columns.
4. **Credentials absent** from an archive, and **another person's data
   absent** (§4.1).
5. **Schema conformance** of the demo account's archive (§2.3).
6. **Scoping**: another user gets a 404 for an export id, can't cancel
   someone's deletion, and a non-admin can't delete anyone else.
7. **Guards**: last admin, demo server, sign-in off, a locked account's
   tokens and ingest keys refused.
8. **Postgres.** CI runs the suite on SQLite. The purge's delete order
   matters only where foreign keys are enforced, so the survivor test also
   runs against Postgres before the wave merges, in CI if a service container
   is added, else by hand on the NEXT server with the result noted in the PR.

## 5. Points settled with the owner

Decisions this spec made that the first 2026-11-13 answers didn't cover. The
owner accepted all eight as written (2026-11-13).

1. **Expense comments** by a deleted account are deleted, on surviving trips
   too. The alternative is to keep the words with no author.
2. **Captures are not in format 1** (§2.6). Captures waiting in review are
   lost in an export. Adding them later needs no version change. *(Added in 5.3, §7.2.)*
3. **Hand-made items on a shared trip are not exported** (§2.4), because
   there's no author column, and this spec doesn't add one.
4. **A shared trip its owner marks for deletion is deleted**; the others get
   7 days' notice and no veto (§3.4).
5. **No "delete now" on the web**, only `--now` on the command line (§3.3).
6. **An admin's deletion can't be cancelled by the person**, who can still
   take their export unless deactivated (§3.6).
7. **The archive folder** defaults to `<TX_ARTIFACTS_DIR>/exports` (§2.5).
8. **The Play Console link** is a page on rundere.app (§3.7). If a reviewer
   rejects it, the fallback is a contact address for deletion requests, which
   on a self-hosted product can only forward people to their operator.

## 6. Build order

1. **8b, the exporter (built):** the registry and its tests, the section writers and
   schemas, the `archive_exports` table, the background build, the fresh
   confirmation helper, the Account page, the retention step.
2. **9b, the purge (built):** the deletion record and the lock, `account_purge.py`,
   trip hand-over, the guards, the emails, the command line, the tests of
   §4.4. Fable 5.2 reviews it adversarially before it merges.
3. **9c, the screens and the apps:** the web pages' wording, the app entries
   and contract changes.
4. **10, release:** the rundere.app pages, the self-hosting notes on backups
   and the export folder.

Migrations: 8b added `archive_exports` (0054); 9b added the deletion record
(`account_deletions`), the pending marker `users.deletion_due_at`, and made
`account_events.user_id` nullable (0055).

## 7. Import, moving and the trip file (proposed)

Status: **proposed 2026-12-22, YONDER-274; agreed by merging.** Built for release **5.3**, with
linked trips and households (owner, 2026-12-23): the trip file (§7.6) and importing an account
(§7.3 to §7.5).

### 7.1 Decisions

- **D-275 — Import an archive.** A person loads their own archive into their account on
  any Run·dere server. They see what will happen before anything is written. Importing
  the same archive twice adds nothing. It works the same in every direction: home to
  home, home to a hosted server, and back.
- **D-276 — The trip file.** One trip, in the archive's trip format, that its owner can
  download and someone else can import as a trip of their own. It is a copy. It isn't
  kept up to date (SPEC-14 is).

- **D-295 — What an import keeps, asks and recognises.**
  1. The person's own **no** to sharing preferences on a trip comes along. A yes never does,
     theirs or anyone's (D-289).
  2. A value about them that is **empty here** starts as the archive's. One that is filled in
     starts as theirs, and so does the theme, because a stored theme can't say whether it was chosen.
  3. **Captures** come back needing review, with the reason "came with your archive", and never
     approved or pending.
  4. The **limits** in §7.7.
  5. The **summary** is kept for up to 30 days in the person's export folder.
  6. A **file deleted before the export** is not made again.
  7. **What moved away and comes back is recognised**, through any number of servers (§7.4). It
     stays as it is here. The version that was changed elsewhere is offered as a second copy, for
     trips and journal entries, and never replaces anything.

Exporting is never limited by a plan or a limit. A read-only account can still do it
(SPEC-15 §4).

### 7.2 What the archive must gain first

Each is an addition, so `format_version` stays 1 (§2.3). All are built, and §2.4 says exactly
what each holds.

| Missing today | Without it | Add |
|---|---|---|
| `cancelled_at`, the reason, and who cancelled as "me" or "someone else", on trips and items (D-268, D-269) | A cancelled trip comes back as live | To `trips/<id>.json` |
| `server_id` (D-284) | The importer can't tell a second import from a new archive | To `manifest.json` |
| People without a login that this person set up: homes, preferences, packing profile | A parent loses what they entered for their children | `people.json`, only for travellers the person owns or manages (D-265, SPEC-16) and that no account is linked to. |
| Captures waiting in review | They are lost, as §2.6 says | `captures.json` |
| How many costs on their own trips they can't see (D-183) | The totals drop with no explanation | A count per trip, with no amounts or names |

### 7.3 What import does with each part

| In the archive | Becomes |
|---|---|
| Owned trips, with timeline, costs, rates, Discover, packing | Trips owned by the importer |
| Trips shared with them | Not trips. Their own additions are listed in the summary, and kept in the archive |
| Travellers on a trip | "Me" is the importer. Each other name becomes a person without a login, or an existing one of theirs with the same name if they choose that in the preview |
| Costs entered or paid by someone else | Kept, with that person as the payer. The importer is recorded as having entered them |
| Journal, places and lists, packing inventory, templates and bags | Theirs. A place they have saved already stays as it is |
| Homes, traveller details, Discovery and packing preferences | Theirs. Where the account already has a value, the preview asks: keep mine, or use the archive's. Keeping theirs is the default; an empty one is filled in. Their name is never changed |
| Their answer about sharing preferences on a trip (D-289) | A no stays a no. A yes isn't brought over, theirs or anyone's: they are asked again here |
| Documents | Stored after the type check and the virus scan every upload gets. With no scanner configured they are skipped and listed |
| Captures waiting in review | Back in review |
| Account settings, log, admin flag, support access | Theme and scenery only. Never a right |

Nothing is sent to AirTrail or AdventureLog (D-146), and importing starts no AI. An imported address
may later reach the prompt of the theme picker (D-259), like any address the person typed. That is
accepted: whatever the text says, the only answer taken is the id of an installed theme.

How it is built (`app/archive_import.py`; what a file becomes is in `app/archive_rows.py`):

- **Me.** The importer needs a traveller first, or the archive's "me" would be nobody. If the
  archive's name for "me" isn't theirs, the preview says so.
- **People.** Someone in `people.json` becomes a person of theirs with homes, details and
  preferences. A name that is only on a trip becomes a name (D-100). A person of theirs with the same
  name is used only when they tick it, and then only what is empty is filled in. Someone in a household
  is changed only by its manager, and the preview offers a manager to bring a person into theirs.
  Nobody with a login is offered or matched (D-199).
- **A capture** waits in review with the reason "came with your archive". It is never approved or
  pending, because the resolver would look it up elsewhere. Its original isn't in an archive (§2.4).
- **Files** keep the day they were first uploaded, which their keeping time counts from. A file already
  deleted before the export is only a name in the archive, and isn't brought over. Each is looked for
  among the importer's own files only, so nobody learns that someone else has the same one.
- **Costs** are written as they are in the file. Nothing is rounded or converted again.
- **What an older or newer server had** and this one doesn't (an activity type, a field, a theme) is
  left out and counted.

### 7.4 The rules

- **Preview first.** Counts by type, what is skipped and why, conflicts, and whether it
  fits this server's limits (SPEC-15 §3). If it doesn't fit, nothing is imported until
  the person picks which trips to bring.
- **New ids everywhere.** The archive's ids are references inside it. The `origins` table
  (SPEC-14 §6.1) maps the original server and id to the new row, per person, which is
  what makes a second import add nothing. A row they deleted after the first import isn't
  brought back unless they ask. An archive from before 5.3 has no `server_id`. Its trips
  are matched by their own id, which is a random uuid.
- **All or nothing per trip.** Each trip is one transaction. A failure leaves the others
  in place, is reported, and can be retried.
- **Older archives always work.** Each format version has an upgrade step to the next, and
  a sample archive of each stays in `tests/`. A newer version than the server knows is
  refused, naming the release to update to. (YONDER-274 asked for this. §2.3 first
  promised only one version back.)
- **It undoes nothing.** To reverse an import, delete the trips it made. The summary page
  lists them.

How it is built:

- **A row they have is never changed.** It is found through `origins`, or by its own id when that is a
  random uuid and the row is theirs. That holds for the archive of this very account, and for one from
  before 5.3. People have no id in an archive, so a name that is unique in it stands for one. Two of one
  name come over once, as two people. A later trip that names one of them gets a new person, unless
  the importer ticks who it is. The preview says so beside the name.
- **"It was here and isn't any more"** is what the preview says of a trip when `origins` knows it and it is
  gone, or when the file says it is or was on this server and it isn't theirs. The second is also what
  someone else's archive gets, and an id that belongs to another person here gets the same answer as
  one nobody has. An account that is younger than every trip said to be from here never had them: that
  is someone who deleted their account and starts again, and everything is offered as new.
- **`server_id` and ids are claims.** They choose what is skipped, never which row is written to.
- **Left out for now, attached later.** When a trip comes in a later import, the journal entries,
  files and captures that came before it get their link to it, if that is still empty. A file never goes
  sooner for it: where the trip's date would remove it earlier, it keeps the day it had.
- **What they were shown is what is replaced.** The preview compares the archive's values about the importer
  with what is here each time it is opened. Its form carries a digest of what it showed for each, never the
  value. Where what is here differs from that when the import runs, or the form says nothing, theirs stays
  and the summary names it.
- **A trip that can't come is named twice.** The preview names it with the reason, and so does the summary
  (50 of them, and how many more), whose counts are lower without it. The checklist says to keep it safe
  before the old account is deleted.
- **How long files stay.** They keep the rule of D-196: 12 months after their trip ends, or after they
  were first stored. For an old trip that day can be past, so every file in the archive, also one that was
  here already, stays at least 30 days from the import, once (`documents.kept_until`). That is decided when
  the file has its trip, as the latest of those days, and importing again doesn't renew it. The preview and the
  summary name those that go within the 30 days, each with its day (50 of them, and how many more), and
  the checklist says to download them before the old account is deleted. A file the rule removed here
  counts as gone, and can be brought back like anything else they had.
- **What another account left** on a traveller (D-294) is never merged with what comes in. On the
  importer's own traveller the preview says it is there, without showing it, and nothing is ticked. Taking
  the archive's deletes it, as saving that page does. On someone without a login it stays, and the archive's
  is left out, which the summary says. What an import saves about the importer is marked as their account's. An unlinked
  account's archive has no name for its traveller, and is imported like any other.
- **Trips they joined on another server** (SPEC-14) aren't theirs. They and the names on them are never in
  an archive, never matched, claimed or changed by an import, and `origins` rows of a link say nothing
  about where an import's rows came from. Journal entries about such a trip come over without it.
- **There and back** (D-295). A row also carries its `origins`, and each is looked up like its own id.
  What an import makes remembers all of them, so home, hosted, home adds nothing, and nor does
  a way round through a third server. They are claims too: looked up among the importer's own rows
  and nowhere else. A made-up one can at worst make a trip of their own count as already here, which the
  preview shows by the name it has here.
- **Changed there in the meantime.** What is here stays as it is, and the preview says so. For each trip
  that is already here it offers the archive's version as a second copy, and one for all the journal
  entries whose date, text or values differ. Neither is ticked to begin with. While they have that
  copy, it isn't offered again. It is a trip or an entry of its own: journal entries, files and places
  stay with the first, and a later export doesn't say where the copy came from. Places, files,
  captures, lists and packing have no second copy, and costs go with their trip.
- **People who come back.** Someone whose name says they came from here is offered as the same person, ticked.
  Their details here are kept, also where they were emptied. One who isn't among their people any more
  isn't added again unless a chosen trip names them. Someone renamed here since isn't recognised,
  and the preview shows them as new.

### 7.5 Moving, in either direction

1. Finish or keep the captures in review.
2. Export here, import there, compare the counts the summary shows for both.
3. Do the checklist the import ends with: password or SSO, forwarding address,
   AirTrail and AdventureLog, API keys, the Claude connector, apps, and inviting people
   again.
4. Delete the old account when ready (D-242). Import never does this.

**A family** moves one adult at a time. Whoever owns the shared trips goes first. As each
person arrives, they ask under Account to be the name they have on the imported trips. An admin
approves that (D-250), or the household's manager for someone in the household. After a manager's
approval the owner of any trip outside the household still lets them in, as SPEC-16 §6 says. Until
then linked trips (SPEC-14) keep both servers on the same plans. An imported person is like any
other here, and there is no second way to connect one. The import's summary and `docs/howto.md` say so.

**Server to server without a file** can come later with the same format. The file stays,
because it works when one server is gone.

### 7.6 The trip file

- A zip with `manifest.json` (`scope: "trip"`) and one trip. Made by the trip's owner from
  the trip page.
- It holds the timeline, names and dates. The owner chooses whether to include notes and
  booking references. It never holds costs, documents, Discover, packing or comments.
- The importer sees who made it and becomes the owner of the copy.

How it is built (`app/trip_file.py`; what may leave is decided in `app/trip_outgoing.py`, which
linked trips use too, SPEC-14 §4):

- **Schemas.** `trip-manifest` and `trip-file` in `schemas/archive/v1/`, strict like the others.
  The trip is a subset of the archive's trip format, not the same schema with holes in it, so
  nothing can be added to the archive and reach a trip file by accident.
- **Who.** The trip's owner only: not a traveller, a viewer, or an admin on an ownerless trip. It
  doesn't ask who they are again, because the trip's PDF already gives the same reader as much.
- **Fields.** Each activity type has a list of its fields in three groups: always, booking
  references, notes. A field in none of them isn't written, and a test fails until it is placed.
  Booking references are the confirmation, seat, cabin and Source (an email's subject or a link that
  often holds the code), and a link in the Map field that isn't to a page of Google or Apple Maps,
  by a list of their hosts and paths. Notes include the trip's
  notes, cancellation reasons and whole **Note** items, titles too. Both are off by default.
- **A pin, label or address leaves only if the field it came from leaves.** With booking references
  off, a pin found from a link in Source stays behind, and so do all the stops, the road, the distance
  and the time of a drive that was read from one. Whatever is ticked, a pin copied from another item
  goes only if a pin that is in the file anyway is at the same spot, because it doesn't say where it
  was copied from and that item may be gone or left out (D-292, SPEC-14 §2). A label that isn't in the item's own text is
  replaced by one that is. A name, an address, or a drive's stops and distance that Run·dere
  filled in from such a link are the item's own text by then, and go. The page says so.
- **Proposed times never go** (D-252). An item with no firm time is left out, and so is a proposed
  time on a firm one: the file goes to someone who would be a viewer here, and further away.
- **A cancelled trip or item stays cancelled.** Who cancelled it isn't in the file.
- **People are names.** `made_by` is the owner's name as a traveller. With no traveller it is empty,
  and never the username. "Me" in the file is whoever made it, not whoever imports it.
- **Importing.** Trips › Import a trip file. Each name becomes a person without a login, owned by the
  importer. The preview lets them say which name is theirs, or none, and match a name to one of
  their own people of the same name. Someone with a login is never offered or matched, because being
  on a trip's roster opens it to them (D-199). A name already taken becomes "Mum (2)".
- **Again.** A trip they have is not imported twice, whether they imported it or it is their own on
  this server. The page links to it. One they deleted since comes back only when they tick that.

### 7.7 Security

An imported file is hostile until proven otherwise:

- Its own upload route and size limit, since an archive can exceed `TX_MAX_REQUEST_MB`.
  At most 10,000 entries, a limit on total unpacked size and on compression ratio, counted
  while reading and not from the zip's own figures.
- Only the paths the format names are read. File names inside it are never used on disk.
- Checksums, then schemas, then references, before the first write.
- Text is stored as text. Links must be `http(s)`. Nothing in it is fetched.
- The importer can create rows only for themself. An archive naming an account, a role or
  an owner has no effect.
- One import at a time per person. Web only, behind a fresh confirmation of identity, as
  the export is. No MCP. Closed on a demo server (D-198). Logged as counts.

How it is built (`app/archive_read.py`, shared by both imports):

- **The upload** has its own limit, `TX_IMPORT_MAX_MB` (100). An admin raises it for an account with
  many files, and what an archive may unpack to follows it. A trip file may also unpack to 17 MB,
  hold 300,000 JSON values, 200 people and 2,000 items with 15,000 filled-in fields, 8,000 pins and
  1,000,000 characters between them. That is far past what anyone enters for one trip, so a trip
  someone made always fits. The compression ratio is of the entries that are read. A road line has
  2,000 points at most and a trip's lines 50,000 together. Making a file thins a longer line and
  leaves out those past the total.
- **The PDF** is where a full trip costs most, so its limits are there, for any trip:
  - One PDF is made at a time on a server. The next few wait up to 8 seconds, then get 503 with
    `Retry-After` and "try again in a moment". Nobody waits, draws or lays out while holding a
    database connection.
  - It draws 100 drive maps at most, and all its maps share one total of points. A drive past that is
    printed without its map, and says so.
  - All its map tiles together may take 20 seconds. After that its maps have the plain background.
  - A trip several times longer than most is laid out in parts, each from a new page. Its pages are
    numbered without the total.
- **Folder entries** in the zip, which zip tools add, are ignored but counted.
- **Dates** are from 1900 to 2199 and a trip is 5 years at most, on the trip, its items and their
  cancellations. A trip outside that can't be made into a file until its owner corrects it.
- **Unknown is not wrong.** A path, field or activity type this server doesn't know is left out and
  counted in the preview, because adding one keeps the version (§2.3). A path that leads outside the
  zip, a repeated or encrypted entry, a missing field or a wrong value refuses the whole file.
- **One upload at a time per person**, from the first byte. A second is told to wait. One that goes
  silent for a minute, or takes over half an hour, is dropped. The file is
  checked before it replaces the one already waiting, so a bad one replaces nothing.
- **Twice at once.** The import looks for the trip again after its first write, when nobody else can
  write, so two that overlap make one trip. What a file says about ids never moves the record of an
  item that is still on another trip.
- **The log** says that an import failed and where, never the error's text: a database error holds the
  values it was given.
- **Between preview and confirmation** the file waits at
  `<TX_EXPORT_DIR>/<user id>/import-<kind>-<token>.zip`, one per person and kind, readable by the
  server's user only. No table: being in that folder, it is deleted with the account (§3.5). It can
  be used for an hour. It is deleted on confirming or cancelling, and an expired one by the next
  upload to the server or the daily job.

And for an account (`app/import_jobs.py`, `app/import_routes.py`, `app/archive_shapes.py`):

- **The limits** are about ten times a large account: 3,000 trips, 100,000 items on all of them,
  2,000 people, 256 MB of JSON, 32 MB and 1,000,000 values in one file, and per trip what a trip file
  may have. Costs with their shares, comments, rates, Discover and packing count together: 10,000 lines
  on a trip and 300,000 on all. One JSON file is in memory at a time. Measured with 300 trips, 9,900 items, 3,300
  expenses, 18,000 packing lines, 3,000 places and 3,000 journal entries: checking takes 4 seconds,
  importing 12 on SQLite and 25 on Postgres, with under 40 MB more memory, and the longest
  transaction 0.2 seconds. The worst file the limits let through takes about 25 seconds to check and 30
  to import, with 0.8 seconds as its longest transaction. One
  archive is checked at a time on a server, and another waits half a minute, then is told to try again.
- **The preview is made once**, with the check, and kept beside the file: what its page shows, which is
  small. The rest of what the check found can be many times the upload, and only the import reads it.
  One person's preview is opened one at a time.
- **Every value is held to its column** before anything is written, also on SQLite, which wouldn't mind,
  and to what the app itself takes: a price of 1 to 4, a currency that exists, shares that add up to their
  cost, a text of 200,000 characters at most.
  What isn't in the schemas, such as a finding's data, a packing plan's notes or saved preferences, is held to the
  shape the app itself stores, field by field. A part of another shape is left out and counted, or the page
  that reads it would fail from then on. So is a null where the app reads a value. A trip with a value that can't be right is named in the preview and stays
  out. The rest comes over.
- **One bad row costs one row**, also for a reason nobody thought of. Only the server failing (a full disk, no
  database) stops an import, and then "Carry on" does the rest.
- **In the background**, one at a time per person. One works at a time on a server, and between two steps, or
  two files to scan, it gives the import of another person a turn. Three can be under way, and a fourth
  waits. How far it is, what was chosen
  and the summary are in `import-run.json` beside the person's archives, for the server's user only. It
  goes with the account, when they say they are done, with the next import, or after 30 days.
- **Stopped half-way** by a restart: what came over is there, and "Carry on" does the rest, for an
  hour. After that the same archive can be chosen again. An account being deleted gets nothing more.
- **The virus scan** happens with no database lock held. After it the account is looked at again, and one
  that is gone, closed or being deleted gets no file.

### 7.8 Tests the build must have

- Export from one server, import to a second, export again, and compare: only ids and
  dates of import differ. On SQLite and Postgres.
- The same archive twice. An archive with a deleted trip. A failed trip in the middle.
- Zip bombs, `../` paths, wrong checksums, unknown and missing fields, a newer version.
- One person's archive imported by another shows nothing of the first person's account
  beyond what the archive holds, and gives no access to anything on this server.
- Odd values in every field the schemas allow, made with a fixed seed, imported, and then every page, API
  and MCP read, archive and PDF of that account opened (`tests/test_archive_import_generated.py`). New pages
  are found by themselves. Run it for longer after changing a schema or a page that reads loose JSON.

Whole-server export and import by an admin (also in YONDER-274) is not in this section. A
database backup does that job for the same version, and it needs its own decision.

## Decisions

- **D-241 — The Run·dere archive.** A person downloads their own data as a
  zip of JSON in a versioned format (`rundere-archive`, version 1) with JSON
  Schemas checked in CI. It holds what they can read in the app, never a
  credential, never another person's data beyond names. Owned trips in full;
  shared trips only what they added. Files included, raw captures not. Built
  in the background, kept 7 days, downloaded from the web after a fresh
  confirmation of identity. No API, no MCP, no admin export. Import is 5.x.
  (built in wave 8b; §2 amended 2026-11-14)
- **D-242 — Deleting an account.** Self-service on the web; amends D-211.
  Locked at once, deleted after 7 days, cancellable by signing in. Owned
  trips with other accounts on them are handed over or deleted by choice, and
  never left ownerless. The person's name stays as a guest on other people's
  trips; audit and AI-call rows stay without them. One purge service, driven
  by the table-ownership registry, serves self-service, admins and the
  command line. The last admin and the demo server are guarded. The apps link
  to the web page. (built in wave 9b; §3 amended 2026-11-14)
- **D-275 — Import an archive.** Proposed 2026-12-22, §7.1. Built for 5.3.
- **D-276 — The trip file.** Proposed 2026-12-22, §7.6. Built for 5.3.
- **D-295 — What an import keeps, asks and recognises.** 2026-12-24, §7.1. Built for 5.3.
