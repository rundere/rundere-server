# SPEC-15 — Running Run·dere for people you don't know

Status: **proposed 2026-12-22 (the owner agreed D-277 that day); agreed by merging.
Nothing here is built.** Release: **6.0**, except §7, which has no release yet.

Run·dere was built for a household or friends whose admin knows everyone. A server that
strangers can join needs more: proof that an email is yours, limits, an operator who can't
browse people, and a clear answer to where data is kept. Everything here is in the open
source server, off or unlimited by default, and useful to anyone hosting for others. Prices,
plans and payment are never in this server.

## 1. A region is a server

- **D-277 — One region, one complete server** (owner, 2026-12-22). Its own database, files,
  backups, mail and AI. A person picks a region before signing up, by signing up on that
  region's server. No account, list or index is shared between regions.
  - Sharing between regions is a linked trip (SPEC-14). Changing region is a move
    (SPEC-13 §7).
  - `TX_REGION` and `TX_REGION_NAME` are labels. The sign-up page, About and
    `/.well-known/rundere` show them, so people can see where their data is kept.
  - Rejected: one app with a database per region (data is still processed wherever the
    app runs, and one routing mistake crosses a border), and a region column (it isn't
    residency).
- **What must also stay in the region:** backups, stored files, logs, outgoing and incoming
  mail, the AI provider, geocoding, the virus scanner and anyone with access for support.
  Map tiles are fetched by the person's own browser. An operator who promises a region
  has to answer for each one. Run·dere's docs will list them.
- One app process per server, as now: jobs and rate limits live in memory. More than one
  needs those moved out first, and isn't planned here.

## 2. Joining

- **D-283 — An email is proven before it counts.** With `TX_AUTH_VERIFY_EMAIL` on,
  signing up creates an account that can only confirm its address. Changing an address
  takes effect once the new one is confirmed, and the old one is told. Links work once and
  expire. The answer never says whether an address already has an account. It needs mail
  to be configured, and is required when registration is open on a server with a region.
  - **Single sign-on asks before joining an existing account.** Today a first SSO sign-in
    adopts a local account with the same username (`TX_OIDC_AUTO_CREATE`). That suits a
    server whose admin runs both. With registration open, the person must sign in to the
    existing account once to connect them.
- **Invitation-only sign-up:** a one-time link that creates one account. A pilot uses it
  instead of open registration.

## 3. Limits

- **D-278 — Limits on an account or a household.** Trips, stored documents (exists, D-196),
  AI calls a month, people in a household, and linked trips. Unlimited by default. A
  server-wide default, and an override per account or household.
  - **Reaching one stops adding, never using.** Nothing is deleted, hidden or slowed. The
    message says what the limit is and what can be done.
  - Viewers and invited people cost nothing against anyone's limit.
  - Checked in one place, `app/limits.py`, by the web, API, MCP, capture and import.
  - Someone's use is shown to them, and to nobody else but the operator, as counts.

## 4. Read-only accounts

- **D-279 — An account can be read-only.** It can sign in, see everything it could before,
  export (D-241), delete itself (D-242), leave links and stop sharing. It can't add or
  change anything else.
  - Set by the operator, with a date and a reason the person sees.
  - Enforced where the caller is identified, by method with a short list of exceptions, so
    a new route is closed until someone lists it. MCP, ingest, forwarded email and
    background jobs follow it. Forwarded mail is refused with a reply, not dropped
    silently.
  - The apps already handle `can_edit: false`. A new `account_state` on `/auth/me` lets
    them explain it.
  - It is not deletion and doesn't start one.

## 5. The operator

- **D-282 — An operator is not an admin.** Amends D-211 for servers that turn it on.
  - The **operator** can create, disable, limit and make read-only an account, see its
    username, email, dates and counts, and see the server's health. They can't see trips,
    travellers, captures or anyone's names beyond the username.
  - **Support access (D-211)** stays the only way to see someone's data: given by the
    person, view-only, with an end date and logged.
  - The `/admin` panel lists every traveller on the server and every ingest key. On a
    server with an operator it is off, and what an operator needs moves to pages that show
    only the above.
  - **An operator API**, off by default, with its own credential and allowed addresses:
    create an invitation, set limits, set read-only, read counts. It takes an account id
    and nothing about payment. A billing system calls it. Run·dere never calls out to ask,
    so a billing system that is down changes nothing here.

## 6. Before strangers share a server

All of these, recorded with a date:

1. SPEC-14's and SPEC-13's tests pass on Postgres, including two unrelated accounts with
   the same bookings, dates and names.
2. A security review by someone who didn't build it.
3. A load test at twice the expected use, and the real cost per person.
4. A restore from backup onto a new machine, timed.
5. Terms, a privacy notice, a contact, and what happens after a breach, checked by a
   lawyer for each country offered.
6. AI stays off until its provider is approved for that region (D-228).

## 7. Viewing a trip without an account (direction agreed, not designed)

- **D-281 — A hosted page shows one trip, read-only, to one named person.** Owner,
  2026-12-22: hosted by a public server, so a home server stays closed. It amends D-122:
  the person has no account but isn't anonymous.
  - The sender's server sends a **guest copy** outbound: timeline, places, first names. No
    booking references, notes, home addresses, costs, documents or journal.
  - **Locked to the person:** the page emails a one-time code to the address the owner
    typed. The link alone opens nothing.
  - **Unreadable by the host:** encrypted before it is sent, with the key in the part of
    the link after `#`. The host keeps the person's email, dates and an unreadable file.
    A prototype must prove this before anyone is told it.
  - Ends on a date (default: a week after the trip) or when removed, and is then deleted.
  - The page is part of this server, so anyone with a public server can host it for their
    own trips.
- It needs a public server, mail and an operator, so it follows §1 to §6. Until then the
  trip PDF is what to send. The PDF can include booking references.

## 8. Settings

| Setting | Default | |
|---|---|---|
| `TX_REGION`, `TX_REGION_NAME` | empty | Labels (§1) |
| `TX_AUTH_VERIFY_EMAIL` | `false` | §2 |
| `TX_LIMIT_TRIPS`, `TX_LIMIT_AI_CALLS_MONTH`, `TX_LIMIT_HOUSEHOLD`, `TX_LIMIT_LINKS` | `0` (none) | §3 |
| `TX_OPERATOR_MODE` | `false` | §5 |
| `TX_OPERATOR_TOKEN_FILE`, `TX_OPERATOR_ALLOW` | empty | §5's API |

An existing server that sets none of them behaves exactly as it does now.

## 9. Build order

1. Verified email, invitation-only sign-up, SSO connecting (D-283).
2. Limits (D-278), then read-only accounts (D-279).
3. The operator role, its pages and API (D-282), with a review of `/admin`.
4. Region labels and the operator's guide in `docs/`.
5. §6's checks.

1 and 2 don't wait for SPEC-14, SPEC-16 or import. Migration: 0069, or the next free number.
