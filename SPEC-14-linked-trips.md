# SPEC-14 — Linked trips: sharing a trip between two servers

Status: **proposed 2026-12-22; agreed by merging. Built so far: D-285, D-284, `origins`, the host side (§3 to §5), the guest side (§6), editing the timeline (§9) and reading costs (D-298) (§12).**
Release: **5.3**, viewing (§1 to §8) and editing (§9) together, with import and households
(owner, 2026-12-23). Where this spec says 5.4, it means the second step of the build. So a
released traveller's link can edit from the start. Both steps are
security-sensitive: each PR that adds an endpoint or a credential needs review
against §7 before it merges.

Today a trip can be shared only with accounts on the same server (D-122, D-199).
Two people on two Run·dere servers can't plan together. A linked trip fixes that:
one server hosts the real trip, and the other person's server keeps a copy that it
refreshes. Their apps keep talking to their own server.

**Not in this spec:** viewing with no account (SPEC-15 §7), moving a trip or an
account for good (SPEC-13 §7), and any two-way sync.

Words used here: the **host** is the server that owns the trip. The **guest server**
is the other person's. The **owner** is the trip's owner on the host. The **guest**
is the person invited. (A "guest" traveller, D-94, is someone with no login. This
spec calls those *travellers without a login*.)

## 1. How it works

```
 Ana, on the host                         Ben, on his own server
 ┌──────────────────────┐    outbound     ┌──────────────────────────┐
 │ Trip (the real one)  │ ◄── HTTPS ───── │ Linked copy, read-only   │
 │ Link: Ben, viewer    │                 │ Ben's own journal        │
 └──────────────────────┘                 └────────────┬─────────────┘
                                            Ben's phone, unchanged
```

1. Ana opens **Sharing** on her trip, presses **Invite someone on another server**,
   types Ben's name and picks *viewer* or *traveller*. She gets a link to send.
2. Ben opens the link. The host's page says who invited him and asks for his
   server's address, then takes him there. Or he pastes the link into
   **Trips → Join a trip** on his own server.
3. Ben's server shows the trip's name and dates, who invited him, which server hosts
   it and what will be shared. He presses **Join**.
4. The trip appears in his list, marked **On** and the host's name.
5. Ana sees "Ben, from ben.example, last seen today" and can remove him at any time.

Every request goes from the guest server to the host. The guest server needs no open
port. The host must be reachable from it.

## 2. Decisions

- **D-271 — The host is authoritative.** One server holds the trip. A linked copy can
  be thrown away and fetched again. There is no two-way sync and no merging: an edit
  is made on the host or it isn't made (§9).
- **D-272 — A link is a person on a trip, not an account.** The host keeps one row
  per link with a role, a display name and a hashed credential. A link can't sign in,
  isn't in any list of users, and opens one trip. It is a fifth tier beside D-199's
  four, and it amends D-122's "access is always a Run·dere user" for this case only.
- **D-273 — The copy is an ordinary trip row marked as linked.** It belongs to the
  person who joined, so nobody else on their server sees it, admins included. Being
  its owner gives none of an owner's powers: `scope.trip_role` checks for a link
  first.
- **D-274 — Only what the role can see crosses.** An allow-list writer and a strict
  schema, as the archive has (SPEC-13 §2.3). §4 lists it.
- **D-284 — A server has an identity.** A random id, made once and kept in
  `server_settings` as `server:id`, published at `/.well-known/rundere`. Links and
  imports (SPEC-13 §7) use it to recognise a server whose address changed. It is not
  a secret and proves nothing by itself.
  - **A restored backup keeps its id:** it is the same server. A copy that runs beside the
    original, such as a test server filled from the real one's database, is a second
    server. Give it its own id with `python -m app.cli server-id --new`.
  - **`link.versions` is empty** wherever hosting is off (§8).
- **D-285 — The share picker offers only people you know.** Amends D-122's picker and
  extends D-265 to accounts. Today the web panel and `GET /trips/{id}/shares` list
  every active account. They will offer accounts whose traveller the owner can
  already see (`scope.visible_traveler_ids`). For anyone else the owner types an exact
  username or email. That makes a request the other person accepts, and the owner gets the
  same answer whether or not the account exists.
  - **Who is offered:** an account whose traveller the owner can see, or one that owns or
    views a trip with them (its username is already in that trip's Sharing panel), or one
    in their household (SPEC-16 §4). An account with no traveller is only known in the last
    two ways. Sharing with any other id is
    refused, the same whether or not it is an account's.
  - **An ownerless trip keeps the whole list, for admins only.** They run the accounts,
    and the apps choose a trip's owner from the same `choices`.
  - **What the owner sees never depends on the account.** Every request waits under the
    text they typed, for 30 days: for a real account, a made-up one, a closed one, or
    someone already on the trip. A "no" isn't shown, and it outlasts asking again
    while that request lives. Someone can have 25 requests at a time.
  - **The account is matched once, when the owner asks,** by email first and then by
    exact username, so a request can't reach someone who takes the name later.
  - **What the other person sees:** on Home and Trips, and at `GET /api/v1/share-requests`,
    who asks and the trip's name and dates. Accepting gives view access (D-122). Until
    then the request gives them nothing, and it makes neither person known to the other.
  - **No email and no notification.** An email would send the owner's words to any address
    with an account here, and take longer for a real account than for a made-up one.
  - **It ends** when it is cancelled, when it expires, or when the person who asked no
    longer decides who sees the trip. No MCP tools, as for all sharing.
  - **Known limits.** Email addresses aren't verified here, so a request by email reaches
    the account that gives that address. A person who said no by mistake can't take it
    back until the request expires, and cancelling and asking again renews it. Anyone with
    an account can put a request, with their username and a trip's name, on another
    person's Home, and a "no" covers one trip.
- **D-290 — A link pauses when nobody could take the trip back, and leaves a mark when it
  ends.** Settled while building the host side.
  - **It pauses** while the owner is deactivated or waiting to be deleted, and while hosting
    is off. The guest server keeps its copy and asks again later (§5.4).
    It also pauses when it was made with only a password and a second step now protects the
    account, until the person says it was them (SPEC-17 §3.2).
  - **It ends** when it is removed, the guest leaves, or the trip is deleted. The host keeps
    the credential's hash and the date for a year, and nothing else, so that the guest server
    is told to delete its copy (§5.1).
  - **A new owner of the trip** gets its links, to keep or remove, but not the last owner's
    unused invitations.
  - **A traveller's link always includes notes and booking references**, because a traveller
    edits the items (§4).
- **D-292 — What sends a trip off this server is the person's to decide, and errs towards
  keeping back.** From the security review of the host side.
  - **A connected assistant or third-party app can't invite, or change what a link shows**
    (§5.3).
  - **A copied pin is sent only where a pin that may be sent is** (§4), whatever is ticked:
    with booking references sent too, the item it was copied from may be deleted or only
    proposed. It holds for a trip file too (SPEC-13 §7.6), which follows the same rules in
    the same code.
- **D-293 — The guest's server trusts nothing from the host but the trip, and keeps a copy
  it can't refresh.** Settled while building the guest side (§6, §7).
  - **Only `410` deletes a copy.** After a `401` it stays and isn't refreshed until the person
    tries again, because the answer may be a proxy's.
  - **Text from another server** goes into no prompt, geocoder, router or link preview here.
  - **A private or `http` host** needs an admin's `TX_INTEGRATION_ALLOWED_HOSTS` (D-152).
  - **The host learns** the person's name as a traveller, this server's id and its address,
    never the username.
  - **A server id already known at another address** is refused. Leave the old link first.
  - **A connected assistant or third-party app** can't look at an invitation, join, refresh,
    confirm a changed server, leave or close a notice (D-292). One that opens a linked trip
    gets the copy.
  - **Leaving** is on the web only. It deletes the copy at once and tells the host once.
    Goodbyes go one at a time for the whole server, so they never hold up a join.
  - **Limits.** A trip names 5,000 people at most in all of its items together (§4). One
    person has two requests to other servers under way at a time. In 10 minutes they set off
    20 to an address they typed (looking at an invitation, joining), and 60 for trips they
    already joined (opening one, **Try again**). The two are counted apart, so an app that
    opens trips can't block **Join**.
- **D-296 — A traveller changes the timeline of a linked trip through its host, one item at a
  time** (§9). Settled while building it.
  - **The host decides, and nothing is queued.** The copy changes only after the host has
    said yes, so the two can't drift apart.
  - **Not through a link:** deleting an item, locking everything at once, undoing a lock,
    the trip's name, dates and notes, sharing and the roster.
  - **A change names the version it changes.** A stale one changes nothing, and the person
    sees both.
  - **`can_edit` stays false on a linked trip,** because today's apps read it as "may change
    the trip". The new `can_edit_items` says that items can be changed.
  - **The host asks no other service because of a change.** A place is looked up on the
    guest's server.
  - **Only the owner is shown that somebody is on another server.** Editors see who changed
    an item, and an assistant that somebody else wrote some of it.
- **D-297 — A traveller files captures on a linked trip by hand, and researches and packs for it
  at home.** Settled while building it.
  - **A capture goes there only when the person sends it.** Never by matching, the trip picked
    while capturing, **Log approved**, or an approval, whoever approves. In review they pick the
    trip, which sends nothing; the page then names the server and lists what it will get; the
    button sends it. On the web only for now. Not with an assistant's or a personal token.
  - **What goes** is the timeline item: its fields, booking reference and notes included, who it is
    for, the place's position on the map, and what a map link in it fills in. The page says so. What doesn't: the captured email, page or file, its subject or address (the item's
    Source stays empty), its price, and any passenger's name.
  - **Never two.** The request's id is made from the booking and the link, so two captures of it
    sent at the same moment make one item. The request is written down before it is sent. One whose
    answer was lost stays open until the host says yes, or that the id was used: a refusal in between
    says nothing about it. It is sent again word for word, also when the capture was corrected
    since or a newer capture of the booking came; the difference follows as a change. **The page
    shows both before the click,** and a click on a page that didn't sends nothing. A request that
    never had a connection to go out on wasn't sent, and isn't sent later either. A capture that was sent, or may have been, is left out of **Reprocess all**.
  - **All or nothing here.** The capture is logged once the host has said yes. If the host is down
    or refuses, it stays in review as it was, with the reason.
  - **A later version** of the booking waits in review like the first. Sent, it changes the item
    there, and leaves what others wrote in fields the booking doesn't have. A cancellation marks
    it cancelled, because a link can't delete (D-296).
  - **There is no undo of sending.** The item is cancelled on the trip's page. When the copy goes,
    the capture stays logged and is no longer on a trip. After joining again nothing here can tell
    whether the item is still there, so review warns before any capture of that booking is sent.
  - **Not the person's own AirTrail or AdventureLog.** Those still wait for their approval.
  - **The capture is kept** by its own dates (D-196), not by the trip's, which the host sets.
  - **Own Discover and packing** are the ordinary ones, on this server, own-only, never sent to the
    host and deleted with the copy, however it goes. The page says so before they leave. Nothing in
    Discover can be put on the host's timeline from there.
  - **The person says where they are going**, because the host's text is looked up nowhere (§7).
    They type a place, or tap a suggestion: that is offered only where a text of the host's is an
    airport code or city in the bundled table, letter for letter, and what is used is the table's
    entry. An assistant can't choose places, because it has read the host's text.
  - **A model and a web search get no date of the host's either**, only the ones the person saves
    beside the places. Weather uses the trip's dates.
  - **Packing** goes by the places, the trip's dates, and each item's type and times. No name,
    note, pin or kind of hotel, and not the trip's name.
- **D-298 — A traveller reads the costs they are part of, as the host has them.** Settled
  while building it. For a traveller whose server takes part in editing, and reads costs (§8).
  - **Which costs:** the ones they paid or have a share in, by the same function as a local
    traveller's view (D-183). Not one they only entered for others, which would need an
    account.
  - **What is sent of one:** its title, date, category, amount and currency, the host's rate and
    converted amount, who paid, and each share.
  - **What isn't,** though a local traveller sees it: notes, comments, where it was logged, and
    which item it belongs to. The first two are free text, a comment's author may not be on the
    trip, and a place is where somebody was. Never the plan, a file or who entered a cost.
  - **People are named only while they are on the trip.** Someone who has left it but is on a
    cost is "someone no longer on the trip", also where a local traveller still sees the name.
  - **Nobody gets another person's costs by having their name.** When the owner types the name
    of someone who left the trip but is on a cost or a change of it, nobody is invited until the
    owner says that it is the same person. For someone else they give a name that tells the two
    apart, because names are unique among a person's own people (D-265). The API answers `422`
    until `same_person` is sent.
  - **The totals, balances and suggested payments are the host's numbers.** The guest's server
    adds nothing up and keeps no cost rows: the block stays one document on the link, so it is
    in no total, archive or export there.
  - **Nothing says that there are other costs.** Without a cost of their own they aren't sent
    the trip's currency either, because the first cost anyone enters sets it.
  - **Costs never stop the trip.** They take the room it leaves (§4), and the newest are listed.
    The rest are counted, and are in the totals. If a stored amount can't be added up, or the
    whole doesn't fit the schema, no costs are sent. On the guest's server, costs that don't fit the
    schema, or name a person twice in one list, are left out as a whole, and the trip is read without them.

## 3. Invitations

- **The link** is `https://<host>/join#<code>`. The code is 256 random bits and sits
  after the `#`, so it isn't sent to the host in the request or written to an access
  log. The host stores only its hash.
- **Opening the page never uses it up.** Mail scanners open links. Only **Join** does.
- **Valid for 7 days, once.** The owner can cancel it before then. Making a new one
  for the same person cancels the old one.
- **Joining is safe to retry.** The guest server makes the credential (256 random
  bits) and sends it with the code. The host stores its hash and marks the code used
  in one step. If the answer is lost, sending the same code and the same credential
  again succeeds, until the invitation would have run out. A different credential fails.
- **Nothing is sent while nobody could take it back.** An invitation can't be used while
  the trip's owner is deactivated or waiting to be deleted (§5.4), nor once whoever made it
  no longer decides who sees the trip, such as an admin who isn't one any more. Nor can a
  traveller's once that traveller has an account on the host: they sign in there.
- **The page hands over in the same way.** It asks for the guest server's address and goes
  to `https://<guest server>/trips/join#<the whole invitation link, percent-encoded>`,
  over `https` only, so the code isn't in a request there either. If they must sign in first,
  it waits in that browser tab. A server with single sign-on only shows its sign-in page for
  this instead of going straight on: a browser carries what is after a `#` through redirects,
  and the identity provider would get it.
- **The person confirms on their own server**, signed in, with a form post. A link
  alone never adds a trip to someone's account.
- The owner may send the invitation by email from the host when mail is configured, or
  copy it. The email holds the link, the owner's name and the trip's name. The address
  isn't stored (a send that fails logs it, as for all mail here), and a person can send
  20 a day. The subject never changes. The trip's name is cut as in the document (§4), and
  either name is left out when it holds something a mail app could turn into a link, also
  when it is written with lookalike dots, marks or characters nobody sees, and when in
  doubt: the mail comes from this server, to someone who may not know it.
- The owner sees the link once, on the page that answers the form. It isn't in a redirect,
  a cookie or the database.

## 4. What crosses

| | Viewer | Traveller, first step | Traveller, with editing (§9) |
|---|---|---|---|
| Trip name, dates, cancelled or not | Yes | Yes | Yes |
| Timeline items with their places | Yes | Yes | Yes |
| Item notes and booking references, with why an item was cancelled | If the owner ticks it | Yes | Yes |
| Who is on the trip, as names | Yes | Yes | Yes |
| Proposed times (D-252) | No | No | Yes |
| Costs they are part of (D-183) | No | No | Yes, read-only |
| The trip's notes | No | No | Yes |

**Never:** journals (D-134), documents, captures and who captured an item, Discover
findings, packing, anyone's preferences or nationality, emails, usernames and account
ids. Nothing says that something was left out, except costs of the person's own that the
list had no room for (D-298).

A viewer on the same server sees booking references and item notes. A linked copy goes to
a server someone else runs and can't be called back, so here the owner chooses, per
invitation, and it is **off by default**. The owner can change it later. **A traveller's
link always includes them:** viewing and editing are released together, and a traveller
edits the items. The invitation screen says so, and that a copy can't be called back.

**What counts as a note or a booking reference** is decided by the trip file's rules
(SPEC-13 §7.6), in one place for both, `app/trip_outgoing.py`. Without them:

- a **Note** item isn't sent at all;
- a source link isn't sent, nor a map link that leads anywhere but to a map;
- a pin, label or address that came from a withheld link isn't sent, nor its copy on
  another item. An item can therefore arrive with no place.
- **A copied pin says only that it was copied,** not from where, and the first item can be
  changed or deleted later. So it is sent only if a pin that is sent anyway, on an item that
  is sent, is at the same spot (D-292), with details on as well. This can hold back a
  harmless pin, never the reverse.
- **A name, an address, and a drive's stops and distance are sent as text, also when Run·dere
  filled them in from a withheld link.** Once saved they are the item's own text, which the
  owner sees and can change, and nothing records where they came from. The page says so
  beside the choice. **The link itself is never copied from Source into Map.** An item saved
  before 5.3 may have such a copy: its Map field is sent like any other.

**The third column** is for a traveller whose server says it can edit (§8). The trip's own
cancellation reason crosses with the trip's notes, and an item that is only a proposal
(D-252) with the proposed times, with who proposed them if they are on the trip. Each item
also carries its version (§9). A viewer, and a server that can't edit, gets none of it.
The costs are a block of their own (D-298), for a server that asked for them (§8): a change
to one changes the document's `ETag` and no item's version.

The payload is one JSON document, `schemas/link/v1/trip.schema.json`
(`additionalProperties: false`). It is checked against the schema before it is sent, and
one that doesn't fit isn't sent. Every row carries a **reference**, which the guest server
treats as an opaque string:

- a trip's and an item's are the host's own row ids: random, and no use without a credential
  for that trip or an account on the host;
- a person's is a keyed digest made for the link. The host's traveller id is a small number
  that is the same on all its trips, so two guests could compare them. The digest stays the
  same for one link, and differs between links.

A trip has at most 2,000 timeline items, 200 people, 5 MB, and 5,000 names in all of its
items' "who it is for" together (an item for everyone names nobody). Over that the answer is
`413`, and a trip with too many items or names can't be shared in the first place. At most
1,000 costs are listed, with 5,000 shares, in 1 MB, and only in what the trip leaves of its 5 MB.
With over 400 balances or suggested payments, or no room for those, no costs are sent.

## 5. The host side

### 5.1 Table `trip_links`

| Column | Holds |
|---|---|
| `id` | uuid |
| `trip_id` | The trip (soft link, house rule 3) |
| `role` | `viewer` or `traveller` |
| `details` | Whether notes and booking references are included (§4) |
| `name` | What the owner called the person |
| `traveler_id` | For a traveller: who they are on the roster (a traveller without a login) |
| `code_hash`, `code_expires_at` | The invitation. Kept after Join until it would have run out, so that Join can be retried (§3) |
| `credential_hash` | Set when joined. Unique |
| `guest_name`, `guest_server_id`, `guest_server` | From the guest server, for display only: length-limited plain text, never fetched |
| `joined_at`, `last_seen_at`, `ended_at` | |
| `created_by`, `created_at` | Who made it. Cleared when the trip passes to someone else |
| `made_with` | `step`: made, or later kept, in a session that passed the person's proven second step. `paused`: it waits for them to say. Empty: made with only a password (SPEC-17 §3.2) |

**An invitation nobody used is deleted** when it is cancelled, runs out, or its trip goes.

**A link that ends leaves a mark:** its credential's hash and the date, with everything
else cleared, the trip and the names included. It is what lets the host answer `410`, so
that the guest server deletes its copy, also when the trip itself is gone. The mark is kept
for 365 days and then deleted. After that the credential is unknown, a `401`: the guest
server stops asking, keeps the copy and tells the person.

**`trip_link_edits`** holds one row for each change made through a link (§9): `link_id`, the
request's id and a hash of what it asked, `trip_id`, `activity_id`, `traveler_id`, what was
done in one word, and when. None of the item's text. It answers a repeated request, counts
towards the limits, and tells the trip's editors who changed an item last. It goes with the
trip, and after a year.

One traveller has at most one link per trip, and a trip at most 50 links and invitations.
`app/ownership.py` declares the table: never exported, like other credentials and sharing
lists (SPEC-13 §2.6).

### 5.2 Endpoints

All under `/link/v1/`, apart from `/api/v1`, so no app or user token works on them and
a link credential works nowhere else.

| Endpoint | Does |
|---|---|
| `GET /.well-known/rundere` | `{server_id, link: {versions: [1]}}`, or `[]` when hosting is off (D-284). No version number of the app and no names |
| `GET /join` | The page a person sees. Reads the code in the browser |
| `POST /link/v1/preview` | Code in, invitation details out: the display name of whoever invites (null when they have no traveller, never a username), trip name and dates, role, what will be shared |
| `POST /link/v1/join` | `code`, `credential`, `server_id`, and optionally `name` and `server` (a host name) in. Marks the code used |
| `GET /link/v1/trip` | The document in §4, with an `ETag`. `304` when nothing changed |
| `POST /link/v1/trip/edits` | One change to one item, from a traveller's link (§9). Answers with the item's reference and the document as it is now, with its `ETag` |
| `DELETE /link/v1/trip` | The guest leaves |

- A wrong, used, expired or cancelled code gets the same `404`.
- A credential that was removed, or whose trip is gone, gets `410`, so the guest
  server knows to delete its copy. An unknown credential gets `401`.
- `410` means it ended for good. While the link is paused (§5.4) or hosting is off (§8)
  the answer is a plain `404`: the guest server keeps its copy and tries again later.
- **Rate limits** (`429` with `Retry-After`): codes that can't be used and unknown
  credentials by address, 30 in 10 minutes each, and a known link's requests by link, 120 an
  hour. A code or credential is looked up first and only a failed one is refused by address,
  so a valid one works however much junk came from the same address. A request's body must
  arrive within 5 seconds.
  - **The limits are per process:** each server process counts for itself, in memory, and
    starts again at zero when it restarts. Run·dere runs as one process; with more, each
    limit is multiplied by their number.
  - **Left for the proxy:** how many requests arrive. A junk request costs Run·dere one
    indexed lookup at most, also once it is refused, and there is no limit on their number
    here, because a limit by address would lock out guests who share it. Against a flood,
    limit requests and connections to `/link/` in the proxy, well above what guests need.
- **Changes** are counted apart from a link's other requests: 240 an hour, and in the
  database 1,000 a day for one traveller on one trip, whichever link they came by, so that
  leaving and being invited again starts no new count. They add at most 500 items a year, and
  none to a trip that has 1,500. A change may not take the trip, without its costs, over 4 MB
  or 4,000 names (§4), unless it was and the change makes it smaller: the rest is for the people on the
  host, because over §4's own limits every link of the trip stops. One request is at most 256 KB.
  A link has two changes in hand at most, in each process: a third gets its `429` at once,
  because each one that waits for the trip holds a database connection.
- `join` refuses a credential that is the code: others have seen the code.
- `last_seen_at` is written at most once an hour.
- No answer may be stored by a proxy or browser, whatever its status, and none repeats what
  was sent.

### 5.3 The owner's controls

The Sharing tab lists links beside shares: name, server, role, last seen, **Remove**.
Only the owner (or an admin for an ownerless trip, D-211) can invite or remove, the
rule sharing has now. The API gets the same (`/trips/{id}/links`). There are no MCP
tools for it, as for sharing (owner, 2026-11-25).

**A connected assistant or third-party app can't invite, nor turn on `details`:** its token
gets `403`. Both send the trip off this server, and an assistant may be acting on words it
read somewhere (D-292). The Run·dere apps, a browser and a person's own API tokens can.

**A changed item shows who changed it** to the people who can edit the trip: "Changed by
Ben" and the date, on the timeline. They undo it as they would their own change. It doesn't
say that Ben is on another server, because only the owner is shown the links. Nor does what an
assistant is told (§7).

Nobody else is shown the links, unlike shares: not the trip's travellers or viewers, nor an
admin under support access. A link names a person and their server.

**A traveller's link belongs to a traveller without a login on the roster.** The owner picks
one, or types a new name, which adds a new traveller to the roster. It never belongs to
someone with an account: being on the roster opens the trip to an account (D-199), and they
can sign in.

### 5.4 When people and trips change

| What happens | The links |
|---|---|
| The owner removes one, or the guest leaves | Ends. The traveller stays on the roster |
| A traveller is taken off the roster | Their link ends |
| A traveller with a joined link gets an account on the host | The link stays. The owner sees it in the list and can remove it. An unused invitation stops working |
| Whoever made an unused invitation can no longer share the trip | The invitation stops working. A joined link goes on |
| The host is restored from an older backup | It is as it was then: **a link removed since is back,** and one made since is unknown (`401`). The owners must look at the Sharing tab after a restore |
| The trip is deleted, also with its owner's account | All end |
| The trip gets another owner (an admin assigns one, or an account deletion hands it over, D-242) | Go on, for the new owner to keep or remove. Unused invitations are deleted: they were the last owner's to give |
| The owner is deactivated, or their account is waiting to be deleted | Pause: `404`, because nobody could take the trip back. They go on if the owner returns. The guest can still leave |
| The trip has no owner | Go on. The admins control them (D-211) |
| The owner's first second step is proven (SPEC-17 §3.2) | A link made with only a password pauses: `404`, and the guest keeps its copy. It goes on when the owner says it was them, or ends when they remove it. An unused invitation made that way is deleted |
| The server requires a second step and the owner has none proven | A link made with only a password pauses, and such an invitation can't be used, until the owner sets one up and answers, or the requirement is lifted |
| Hosting is turned off | Pause. They can still be seen and removed |

## 6. The guest side

### 6.1 Table `linked_trips`, and the copy

`linked_trips`: `id`, `user_id`, `trip_id` (the local copy), `host_url`,
`host_server_id`, `role`, `name`, `credential_ct` (encrypted, D-151), `etag`, `state`,
`refreshed_at`, `last_error` (one of this server's own codes, never the host's words),
`created_at`. For joining: `invite_hash`, so that the same invitation finds the same row
after a lost answer or a double click. For a changed host: `seen_server_id`. For
editing (§9): `editing`, whether the host takes changes, and `you`, its reference for the
person who joined. `costs`: what the host sent of their costs (D-298), or null. `places`: where the person says they are going, and
the dates a model may be told (D-297). A new invitation after a refused link keeps them. For refreshing: `tried_at`, `next_at`, `failures`, and `claim` with `claim_until`, which let one
process at a time ask the host and write.

| `state` | Means | Refreshed |
|---|---|---|
| `joining` | The invitation was sent and the trip hasn't arrived. The row and its credential are stored before the host hears either | Once the host has accepted |
| `ok`, `unreachable` | Up to date, or the last try failed | Yes, backing off |
| `refused` | `401`: the host doesn't know the credential. The copy stays, because the answer may be a proxy's, and the person can try again | No |
| `changed` | Another `server_id` answers there | Not until the person confirms the one the page shows |
| `ended` | `410`. The copy and the credential are gone. The row is the notice to the person, deleted when they close it or after 30 days | No |

A person has 100 linked trips at most. A server that gives the id of one the person already
knows at another address is refused: a server says its own id, so it could say another's.

The copy is a `trips` row with `source = "linked"` and the person as `owner_id`, with
`trip_activities` rows under it. A refresh updates rows in place by their reference,
so an item keeps its local id. The apps' caches, offline copies and journal links
depend on that. The mapping lives in one table, `origins` (`user_id`, `via`, `server_id`,
`kind`, `origin_id`, `local_id`), which import also uses (SPEC-13 §7.4). `via` is `link`
or `import`, so a person can hold a copy they imported and a linked trip of the same
original. A row outlives the local row it names, which is how an import knows something
was deleted here. For an item of a linked trip it also holds the `version` the host gave it
(§9). The code that removes a linked copy removes its `origins` rows itself.

People on the trip become traveller rows with a new `link_id` column. They are left
out of every picker and of name matching on captures, belong to the joining person,
and go when the link goes. They never enter a household, are linked to an account or
take a name from one of the person's own people (SPEC-16 §6), and nobody on a linked
trip waits for its owner to agree to their account. "Me" is the joining person's own traveller. Joining is not a yes
to counting anyone's preferences (D-289): nobody on a linked trip is asked, counted or
listed as not included.

**What the host learns about who joins:** the person's name as a traveller, never the
username, and this server's id and address. The page says so before they press Join.

### 6.2 What each part of the app does with a linked trip

| Part | Rule |
|---|---|
| `scope.trip_role` | `viewer`, or `traveller` when the host takes this person's changes (§9). Never `owner` |
| `can_edit_trip`, `can_manage_trip`, sharing | No, for a traveller too |
| Adding, changing, moving and cancelling timeline items | Asked of the host for a traveller (`scope.edits_through_host`, `app/linked_edits.py`). Otherwise no |
| Deleting an item, locking everything at once, undoing a lock, and an item from Discover or a saved place | No |
| `filing_trip_filter` | Leaves it out, so no rule, batch, app or assistant files there. The person can pick it in review and send the capture themself (D-297), where the host takes their changes. Otherwise review says why it isn't offered |
| Home, Next up, countdowns, trip lists, map, PDF, calendar-like views | Included |
| Matching the next trip's theme (D-259) | Included |
| Journal | Allowed, attached by the soft link. Removing the trip unlinks entries and never deletes them |
| Costs | Theirs, read-only, when the host sends them (D-298): a Costs tab without a plan, and the API's and MCP's ordinary reads, where `plan` is null. Every way to add, change, settle or comment refuses. Gone once the host says that they are a viewer, or sends none |
| Discover and packing | A traveller's own, kept on their server and never sent (D-297). For the places they chose. A viewer has none; a traveller made a viewer has theirs again if they are made a traveller again |
| Archive (D-241) | Left out, their own Discover and packing for it included, except the person's own journal entries. The README and the question before leaving say so |
| Deleting the account (D-242) | Tells the host, deletes the copy and the credential. A host that can't be reached doesn't stop it |
| Deleting the trip | The button reads **Leave trip** |
| Support access (D-211), sharing on to others | Not available on a linked trip |
| Prompts to a model, geocoding, road routes, link previews | Never with a linked trip's text (§7). A place is shown where the host put its pin, and otherwise has none |
| A trip file (D-276) | Not offered: only a trip's owner makes one, and the owner is on the host |
| `TripSummary.owner_id` | Null: the owner has no account here |
| `TripSharesOut.owner` | "Someone on ana.example": the host doesn't send the owner's name (§4). Never the person who joined, and never null, which the apps read as an ownerless trip |

Several places compare `trip.owner_id` with the user directly instead of asking
`app/scope.py`: `app/archive.py`, `app/account_deletion.py`, `app/account_purge.py`,
`app/trips/routes.py` and `app/api_v1.py`. Each must be moved to a scope helper or
shown to be safe. A test walks every write route against a linked trip and expects a
refusal, and again on one whose host takes changes: there the routes that ask the host are
listed, and with the host down not one of them changes the copy.

### 6.3 Refreshing

- When the person opens the trip and the copy is over 5 minutes old. The page shows
  the copy at once and updates it when the answer arrives.
- In the background: hourly while the trip is under way or starts within a week, every
  6 hours otherwise, not at all once it has been over for 30 days.
- A failure backs off to once a day. The trip stays, labelled "Last updated 3 days
  ago. ana.example isn't answering."
- On `410` the copy is deleted and the person is told that the owner stopped sharing
  it. Their journal entries stay.
- If the host's `server_id` changes, refreshing stops until the person confirms.
- `404`, `413`, `429`, any `5xx` and no answer keep the copy: 15 minutes, 1 hour, 6 hours,
  then once a day, and never sooner than `Retry-After` says (a day at most).
- No database transaction is open while a host is asked, and at most 6 are asked at once,
  2 of them for one person.
- What a person sets off is limited (D-293): 20 in 10 minutes for looking at invitations and
  joining, and apart from those 60 in 10 minutes for **Try again** and opening an old copy.
  Changes (§9) have their own 120 in 10 minutes. They share the two places of one person.
- The background round waits for no host. One that is still answering is left out of the next
  round, and gets a minute of each at most.
- A trip that ends before it arrived leaves nothing, and the person is told that it stopped
  being shared.
- With joining turned off, copies stay as they are, say so, and can still be left.
- Leaving deletes the copy at once and then tells the host, once. A host that can't be
  reached isn't asked again: its owner sees the link until they remove it.

## 7. Security

| Threat | Answer |
|---|---|
| A forwarded or leaked invitation | Used once, 7 days, and the owner sees the name and server that joined |
| A stolen credential | Opens one trip. A traveller's can change its timeline items, within limits, and can't delete one. Removable at once. Hashed on the host, encrypted on the guest server |
| The address of a host points inside the guest's network | Every call uses `netpolicy.guarded_opener()` (D-152): vetted address, no redirects. `https` only, unless an admin has allowed that host in `TX_INTEGRATION_ALLOWED_HOSTS`, the list D-152 already has |
| A hostile host | A 5 MB limit, 20 seconds for the whole exchange (the name's look-up and connecting included), at most 2,000 items, 50 stops on one and 5,000 people named on them, plain text only. Known fields must match the schema and unknown ones are dropped. Links are shown only if they are `http(s)`. Nothing it sends is run or fetched. A reference is looked up only among the rows of its own copy |
| A hostile guest server | A change names fields from §4's allow-list and nothing else. Every value is checked here again: type, length, dates, links, and that people and the item are on this trip. What fails is refused with a fixed code that repeats nothing. Its pins are kept as positions and the host asks no other service because of a change: a link in one is opened, or an address looked up, only when somebody on the host saves the item. The job that looks places up after an update leaves these items out |
| Text from another server reaching an agent | Marked as coming from another server in MCP answers (`from_another_server`). On the host, an item somebody changed through a link says that somebody else wrote some of it (`written_by_others`). Neither is ever treated as instructions. On the guest's server it goes into no prompt |
| Someone makes a victim join a trip | A signed-in form post with CSRF protection, showing the host |
| Guessing codes or trip ids | 256-bit codes, one answer for every failure, rate limits |
| A copied trip outlives its link | Can't be prevented on someone else's server. The invitation screen says so |

No credential or code is written to a log, an error or `account_events`. Joining,
leaving, inviting and removing are recorded there without them.

## 8. Settings, versions and the apps

- **Off by default.** `TX_LINKS_HOST` lets this server's trips be shared out, and needs
  `TX_PUBLIC_BASE_URL`. `TX_LINKS_JOIN` lets its people join trips elsewhere, and needs
  `TX_SECRETS_KEYS` or `TX_SECRETS_KEY`. A demo server has neither (D-198).
- **Hosting needs an `https://` address and sign-in** (`TX_AUTH_REQUIRED`). Without them it
  stays off, and start-up says so. While it is off, `/join` and `/link/v1` answer like any
  address that isn't there. Existing links aren't deleted: they work again when it is on.
- **Protocol versions.** The version is in the path. A server supports the current one
  and the one before, because self-hosters update when they like. Both sides ignore
  fields they don't know in answers they read, and send only what the schema names.
- **Editing is agreed for each answer.** A server that can edit sends `Rundere-Accepts:
  editing` when it asks for the trip. A host that takes changes answers a traveller with
  `editing: true` and the rest of §4's third column. Without either, everything stays
  read-only, so an older server on one side needs nothing.
- **Costs are agreed in the same way, by a word of their own** (D-298): `Rundere-Accepts:
  editing,costs`. `editing` alone means what it meant before, and is answered without them, a
  change's answer included. `costs` alone gets nothing. The words are separated by a comma and
  no space, because a host from before costs compares each as it stands.
- **iOS and Android** need no update to show a linked trip: it is a trip with
  `my_role: viewer` and `can_edit: false`. New optional fields on `TripSummary`,
  `hosted_on` and `refreshed_at`, let them label it. When the host takes changes `my_role` is
  `traveller`, and the ordinary item calls work. `can_edit` stays false, because today's
  apps read it as "may change the trip" too. The new `can_edit_items` says that items can be
  changed, on every trip. Capabilities: `linked_trips` when
  joining is on, `trip_invites` when hosting is on.
- **To prove before release:** the current iOS and Android builds open a linked trip on
  every screen, offline and in the widgets, with no error.

## 9. Editing (5.4)

A traveller changes the timeline of a linked trip from their own server, and reads the costs
they are part of (D-298). They send captures there by hand, and have their own Discover and packing at
home (D-297). Entering costs across servers
is a later decision, because a balance must not depend on a server being up.

**A change goes through.** Ben's app writes to his server as now. His server sends the change
to the host and waits. The host decides and answers with the trip as it is now, and only then
does his server write, exactly what a refresh would. An assistant that may edit Ben's own
trips can do the same, and like any assistant it only proposes times (D-254).

**What can be done:** add an item, change its fields, type and people, propose a time, lock
it in, unlock it, withdraw a proposal, cancel an item and restore it. **Not through a link:**
deleting an item, locking everything at once, undoing a lock, the trip's name, dates and
notes, sharing and the roster. They stay with people on the host.

**The request** is `schemas/link/v1/edit.schema.json`: one action on one item.

- **It says only what changes.** What the host kept back, cut short or holds in a field this
  protocol doesn't know is never overwritten by a copy that lacks it. Another type drops the
  fields of the old one that were sent and that the new one doesn't have, and no others.
- **It names the version it changes.** A version is a digest of the item as it is sent to that
  link, so a change the guest can't see doesn't get in the way. If it isn't the current one
  the host changes nothing and answers `409` with the trip. The host compares and writes under
  one lock.
- **It has an id.** The same request sent again after a lost answer changes nothing more and
  gets the trip as it is now. The id with other content is refused. A form keeps its id while
  it is open.
- **The host applies its own rules**, the ones for a traveller with an account, and records
  who did it as the link's traveller. That gives them no account and makes nobody count in
  the trip's preferences (D-289).
- **A place** is looked up on the guest's server, from what was typed there and never from
  the host's text (D-293). A link counts only in a field the person changed: clearing the
  Map link doesn't make one of the host's in Source theirs. The host keeps the position, marked as found by a guest. One
  found by opening a link goes only to the people who are sent the link. A place that isn't
  found stays without a pin until somebody on the host saves the item.

| The host answers | When | Ben sees |
|---|---|---|
| `409` `stale` | The item changed since | What he typed beside how it is now, with the host's version of what he left alone. Saving again puts his in place |
| `409` `missing` | It was deleted | What he typed, to add as a new item |
| `409` `reused`, with the `ref` of the item it was used for | The id was used for something else | How the trip is now |
| `422` `invalid`, `not_now`, `full` | It doesn't fit, can't be done in the item's state, or is over a limit | Why, with what he typed |
| `403` `not_allowed` | The link is a viewer's now | That he can only view it. The buttons go |
| `410`, `404`, `429` | Ended, paused, too many | As for a refresh, with what he typed where the copy stays |

**If the host can't be reached the change fails** and the page says that it may not have been
saved, because only the answer may have been lost. Everything typed stays, nothing here
changes, and saving again is safe. Nothing is queued, as with the apps' own writes (D-264).
An app or assistant gets `503`, or `409` for a stale item, with the reason in words.

**The host's own item form** does the same for the people there. It carries a digest of what it
writes (the type, the fields, who it is for) from when it was opened, and a save compares it
while it holds the item. If somebody changed the item meanwhile, on either server, the form
comes back with what was typed beside how the item is now, and nothing is written until it is
saved again. This is the web's form on every trip. The API's calls name single fields and
stay as they are.

**Someone who waits for the trip's owner** (SPEC-16 §6) changes nothing through a link they
had before they got an account: it is read-only until the owner lets them in. A manager who
acts for a person gets nothing from that person's link, on either server.

**It stops at once.** Removing or pausing the link, taking the person off the roster and
making them a viewer are checked under the lock that writes, so a change on its way when it
happens isn't made.

## 10. When a direct link can't work

If the host is on a home network and the guest isn't on it, there is no link. The owner
can send a **trip file** (SPEC-13 §7.6), or move the trip to a server both can reach.
A relay would put someone else in the path of private data, so there is none.

## 11. Tests the build must have

The first is `scripts/check_links.py`: two real servers, one on Postgres when given one.

- Two app instances with separate databases: invite, preview, join, refresh, edit on the
  host, edit through the host, remove, leave.
- The payload for each role holds nothing outside §4, checked on a trip that has a
  journal, documents, packing, costs and proposals.
- The balances a guest reads are the ones a local traveller in their place reads. A cost they
  aren't part of changes nothing in the document, its `ETag` included.
- A capture sent from two tabs at once, or again after a lost answer, is on the trip once. No rule,
  batch, app or assistant sends one.
- Discover and packing with every service recorded: no request holds a word of the host's.
- Another account on either server, and an admin, can't see the link or the copy.
- Every write route refuses a linked trip (§6.2).
- A lost answer to **Join** can be retried. A second person can't use the same code.
- A host answering with a redirect, a private address, too much data, unknown fields or
  the wrong schema.
- Version 1 against version 2, both ways, once there is a version 2.
- On Postgres as well as SQLite (§12).

## 12. Build order

1. Groundwork: the share picker (D-285), the trip list's per-trip role queries,
   the test suite of two unrelated accounts, Postgres in CI.
2. Server identity and `origins`; the archive's cancelled fields and the trip file
   (SPEC-13 §7).
3. Host side: `trip_links`, invitations, `/link/v1`, the Sharing tab.
4. Guest side: `linked_trips`, the copy, scope rules, refreshing, Join and Leave.
5. The API, capabilities, contracts, and the apps' labels.
6. Release 5.3 after a real test between two servers, one with no open port.
7. Editing: changes to the timeline, then Discover and packing, filing captures, costs to
   read.

Migrations: 0065 (`trip_share_requests`, D-285), 0066 (`origins`), then one each for the
host side (`trip_links`) and the guest side (`linked_trips`,
`traveler_identities.link_id`), and 0073 (after 0076) for editing (`trip_link_edits`,
`linked_trips.editing` and `you`, `origins.version`), 0077 for costs (`linked_trips.costs`)
and 0079 for places (`linked_trips.places`).
Re-check the numbers after merging `main`.
