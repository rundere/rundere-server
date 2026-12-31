# Run·dere (formerly Yonder) — Setup & Usage Guide

> Current for **v5.2.1**.

## 1 What you need

- Docker Engine + Compose
- PostgreSQL 16 (bundled as `rundere-db` in the stack)
- A reverse proxy with public HTTPS (e.g., Traefik). If the Google add-ons are
  all you need from outside, expose only `/ingest`; the reference stack's public
  host also serves the web UI and the machine endpoints (`/mcp`, `/oauth/*`,
  `/.well-known/*`, `/api/v1`) that the iOS app and AI assistants use.
  The Run·dere container must reach the proxy and any tools it calls; put it on whatever existing Docker network(s) those use — one or several.
- Google account for the Gmail/Calendar add-ons
- Optional external targets: AirTrail 3.13+ (flights), AdventureLog
  (trips/places). Each person connects their own under **Settings →
  Connections**; without them Run·dere still records everything to its own
  built-in trips.
- Optional services: Ollama + an LLM model (extractor for free-form text, and
  Discovery's LLM tier), Photon (geocoder), SearXNG (Discovery's LLM-tier web
  search), CrowdSec (hardens `/ingest`)

## 2 Deploy Run·dere

1. Pull the image (built by CI on each version tag), or build locally:

   ```bash
   docker pull ghcr.io/rundere/rundere-server:latest
   ```

2. Deploy the reference stack, `deploy/docker-compose.example.yml`.
3. Set configuration via `TX_`-prefixed environment variables.
4. Database migrations run automatically when the container starts.

## 3 Create capture keys

```bash
docker compose exec rundere python -m app.cli create-key <client-name> --user <username>
```

One `/ingest` API key per capture client; it is printed once, so keep it safe.
(Most people make theirs in **Capture Hub → Set up** instead; see
[capture.md](capture.md#the-google-add-ons).)

## 4 Set up home profiles

- One-time setup: **Administer → Home profiles**.
- Define your home airport(s) and area(s).
- Places inside home are never logged as somewhere you "visited" — only as a
  journey's endpoint; purely-home movement is not a trip.

## 5 Set up travellers

- Define traveller identities in **Administer → Travellers** (self or guest).
- On a flight, pick who flew. A flight logs to your AirTrail only when you're
  on it (your account's own traveller); someone else's booking never does.
- A traveller can carry a nationality (used by Discovery's visa resolver) and
  is the person a Discovery/Packing profile ultimately hangs off of.

## 6 Connect capture surfaces

### Gmail & Google Calendar add-ons

Personal Apps Script projects installed for your own account. They POST matched
items to `/ingest`. Setup steps are in [capture.md](capture.md#the-google-add-ons).

### Web pages & Maps directions (built in)

The built-in Capture Hub requires no external client.

## 7 The dashboard — your starting point

Open Run·dere's root URL (e.g. `https://rundere.example.com/`) and you land on the
**dashboard**, not a 404. It's the front door for daily use:

- **What's next** — the trip currently under way, or the soonest upcoming one,
  with a day countdown and a link straight into it.
- **Review pipeline** — a live snapshot of the same buckets the review queue
  uses (Needs you / Waiting for a trip / Ready to Approve / Approved / Logged /
  Total), each one a link straight into that bucket.
- **Capture activity** — how much has come in today, what's still waiting to
  be processed, and what couldn't be read.
- **Go to** — one-click links into Capture, Review, Trips, and every settings
  page (Home profiles, Packing profile, Discovery profile, Travellers, Rules,
  Tables).

## 8 Capture a web page or drive

### Bookmarklet (primary, for web pages)

Use the bookmarklet on the Capture Hub to capture the current page.

### Paste source, a public URL, or a Maps link

You can paste raw HTML source, provide a public URL, or paste a Google Maps
directions link into the Capture form.

## 9 Process & review

- Click **Process new captures** to run extraction and resolution on demand.
- The review queue sorts items into buckets you work left to right:

  `Needs you → Waiting for a trip → Ready to Approve → Approved → Logged → Everything`

## 10 Correct & approve

1. Open an item to see what was read. Every field is editable, and **anything
   you change is locked** so a later capture can't overwrite your correction.
2. Choose who flew.
3. Use the two independent trip pickers:
   - **AdventureLog** — file the item into a specific collection; candidates
     whose dates contain the item are marked.
   - **Run·dere** — link it to one of your in-house Run·dere trips (independent of
     AdventureLog). If exactly one Run·dere trip's dates contain the item, it is
     linked automatically.
4. Approving only **stages** the item; nothing is written until you log the batch.
5. Editing or re-assigning re-checks the item.

## 11 Log to your trackers

Two-step and irreversible:

1. A **dry-run preview** shows exactly what each approved item will write:
   - **AirTrail** — the flight
   - **AdventureLog** — transportation/lodging/note + locations, filed under the trip
   - **Run·dere** — a trip activity on the linked trip

   with a "cannot be undone" warning.
2. Confirm to execute.
3. Re-running is safe: an already-written record is skipped (each target dedups),
   so nothing double-writes.

## 12 Your trips — timeline, Discovery, Planning

Open **Trips** to work with Run·dere's own trip system directly — it exists
alongside AirTrail/AdventureLog, not only as a mirror of them.

### Timeline

Every trip has a day-by-day timeline of activities (flights, lodging, drives,
notes, and more). Captured items linked to the trip appear automatically;
anything else you add by hand from the trip page.

### Send someone a trip, or import one

**Trip file** on a trip you own downloads a copy for someone who has their own
Run·dere. It holds the timeline, places, dates and everyone's names. Tick
**Notes** or **Booking references** to add those. It never holds costs, files,
Discover, packing, comments or proposed times. Once it's sent, you can't change
it or take it back.

To bring one in, open **Trips → Import a trip file** and choose the .zip as you
received it (if your computer unpacked it, download it again). Run·dere asks for
your password, then shows what is in the file before adding anything. Say which
name is you, if any. The others are added to your people without a login. The
trip is yours from then on, and importing the same file again adds nothing.

### Move your account to another server

This works in either direction: from home to a hosted server, back again, or between two
servers of your own. Nothing is deleted on the old one.

1. **On the old server,** finish what waits in your Inbox if you can. Captures that still wait come
   along, but the original email or page doesn't.
2. **Account → Export my data.** Build the archive and download it. Keep it private: it has no password.
3. **On the new server,** sign in, set up your traveller, and open **Account → Import my data**. Run·dere
   asks for your password, then shows what is in the archive before adding anything.
   - Untick the trips you don't want.
   - Tick the people who are already among yours. Otherwise a second person is added.
   - Where both servers have something about you, such as your homes, choose which to keep.
4. **Compare the counts** the import ends with. It says what was left out and why.
5. **Set up again** what an archive never holds. The summary lists it: your password or sign-in, the
   forwarding address and capture keys, AirTrail and AdventureLog, API tokens, the Claude connector,
   the apps, and the people you share trips with.
6. **Delete the old account** when you're sure, and have downloaded the files the summary says won't stay.

Good to know:

- Importing the same archive again adds nothing, and doesn't undo your changes. What you deleted
  stays deleted unless you tick it. If you took new trips on the old server meanwhile, export again and
  import that: only what is new is added.
- Trips others shared with you aren't recreated. Their owner has to move them, or add you here.
- Files are skipped when the new server has no virus scanner (`TX_CLAMAV_URL`). Set one up and import
  the archive again to get them.
- Files of trips that ended long ago don't stay: a server removes a file 12 months after its trip. The
  preview and the summary name those that go soon. They are on the new server for 30 days at least, so
  download the ones you want to keep before you delete the old account.
- If the archive is too large to upload, whoever runs the server can raise `TX_IMPORT_MAX_MB`, and the
  limit of a reverse proxy in front of it.
- Going back later? Export from the new server and import on the old one. Run·dere recognises what
  first came from there, also after a stop at a third server, and adds only what is new.
- What is already here stays as it is, even if you changed it on the other server. The preview
  can bring the other version of a trip or journal entry too, as a second copy.

**A family** moves one adult at a time, starting with whoever owns the shared trips. When the next
person gets an account, they enter their name exactly as it is on those trips and ask to be that person.
An admin agrees on the Users page, or a household manager for someone in their household. From then
on they see those trips. Their own preferences count only when they say so themselves.

### Who's traveling

Add companions from your saved Travellers, or quick-add a generic guest by
name. The `self` traveller is linked automatically when you create a trip.

Someone with a login whom you add is asked, on their Home and on the trip page,
whether their food, allergy, budget, interest and mobility preferences count in
its plans. Until they say yes, the trip says "Not included" with their name.
Others may have saved nothing, so ask everyone about allergies yourself. They can change their answer on the trip
page, and nobody can answer for them.

### Looking after a child's account

Under **Settings › Household**, a manager of the household can create an account for someone, if whoever
runs the server allows it. You get a link to give them. It works once, for 24 hours, and they choose
their own password. Later you can make a new link, sign them out, turn the account off and on, clear a lost
second step, delete it, or release it, which makes it an ordinary account for good.

You can look at the trips the account owns: open **Trips** and tick **Accounts I manage**. You can't change
them, and you don't see its Inbox, journal, documents, packing, preferences or costs. The person sees on
their Account page who manages it, what was done and who looked, and everyone on those trips sees it on the
**Sharing** tab. An account that already exists can join your household, and is never managed.

### Sharing new trips with your household

Under **Settings › Household**, **Share my new trips** lets everyone in your household view the trips
you make from then on, or that your bookings make. It is off until you turn it on, and only you can.
They see the timeline with notes and booking references. They can't change your trips, and don't see
costs, packing or your journal. Trips you already have,
ones that are over when you add them and ones you import aren't shared.

A trip's **Sharing** tab says who sees it through the household. **Stop sharing this trip with the
household** takes it back for good. **Always keep** goes on sharing it with one person, in the
household or not. When you or they leave the household, the rest ends.

### Sharing with someone on another server

If your server allows it (`TX_LINKS_HOST`), the trip's **Sharing** tab can invite
someone who uses Run·dere on a server of their own. Type their name and choose
whether they follow along or are travelling. You get a link to send them, shown
once. It works for one person, for 7 days.

- **Their server keeps a copy** that stays up to date. Someone following along can only read it.
- **They get** the dates, who is on the trip, and the timeline with its places. Notes
  and booking references go too if you tick them, and always to someone travelling.
  Someone travelling also reads the costs they are part of, without notes, comments or
  your plan. Documents, Discover, packing and journals never go.
- **Remove** stops it, and their server is told to delete its copy. What already
  reached their server can't be called back.

### Joining a trip on another server

Got such a link? If your server allows it (`TX_LINKS_JOIN`), open **Trips → Join a trip**
and paste it, or open the link and type your own server's address. You see the trip and
who invites you, and what they will see of you, before you press **Join**.

- **The trip appears in your list** with the name of the server it is on. You can read it,
  and write about it in your own Journal, but not change it.
- **If you were invited as a traveller** and the other server is new enough, you can also
  change the timeline, and a **Costs** tab shows the costs you are part of, with that server's
  balances. Costs are added and changed there.
- **Send a capture there.** In the Inbox, pick the trip for a booking. The page shows which
  server gets it and exactly what: the booking with its reference and notes, not the email
  or its price. Nothing is sent until you press **Save & send**, and nothing else sends it:
  not matching, not **Log approved**, not an assistant. If the other server doesn't answer,
  the capture stays in your Inbox and you can press it again without making two.
- **Your own Discovery and packing list** work on such a trip too, and stay on your server.
  Press **Choose places** first and say where you're going: nothing the other server wrote is
  looked up. Both are deleted when you leave the trip or it stops being shared.
- **It updates by itself,** and when you open it. If the other server doesn't answer, you
  keep the last copy and see how old it is.
- **Leave trip** deletes the copy. If the owner stops sharing, the copy goes too and Trips
  tells you. Your Journal entries stay either way.

### Discovery — the pre-trip briefing

Click **Run Discovery** on a trip to generate a local research pass over nine
topics: weather, currency (with a per-trip currency calculator), plugs &
voltage, visa & vaccination, safety & transport, events & activities, food &
drink, language, and packing pointers. Weather and currency come back in
seconds from free public APIs; visa/safety/events/food and regional language
take longer — they search the web through your self-hosted SearXNG and
synthesize with your local Ollama model, so nothing leaves your network.

The currency calculator converts from your **base currency** (set on your travel
profile). The deployment's configured currencies (`TX_DISCOVERY_BASE_CURRENCIES`)
are always shown too, so leaving your base currency blank just uses those.

Every finding is reviewable: edit the text, re-run a single topic, or leave it
as-is. Set your **Discovery profile** (**Administer → Discovery profile**) once
— dietary restrictions, drink/activity interests, a budget ceiling, mobility
needs — so the searches reflect what you'd actually want to see.

### Planning — the Packing Plan

Click **Generate packing plan** on a trip to turn its dates, derived locations,
Discovery findings, and detected trip type(s) (beach, business, hiking, …)
into a categorized, bag-assigned checklist. Tick items off as you pack, remove
ones you don't need (bring them back any time), or add a trip type by hand if
auto-detection missed one.

Set your **Packing profile** (**Administer → Packing profile**) once — bag
size, laundry comfort, packing style, must-have items — so every plan starts
from your real habits.

### Syncing with AdventureLog

Push a trip to AdventureLog (**Push to AdventureLog** on the trip page) to
create a linked collection. It is private in AdventureLog unless you tick **Make it
public**, and what you push to it later is as public or private as the collection is
there. From then on, `/trips/{id}/adventurelog` is a
two-way sync page:

- **Push** selected timeline activities and approved Discovery findings into
  the collection. Re-pushing is safe — Run·dere marks what it wrote and updates
  those records in place instead of duplicating them; a note that would
  overwrite something already in AdventureLog asks you to confirm first.
- **Pull** AdventureLog's own transportation/lodging records into the Run·dere
  timeline, in case someone edited the trip directly in AdventureLog.

## 13 Scenarios & edge cases

### An item "Needs you"

It needs a human decision — usually which trip it belongs to (pick one in the
AdventureLog picker) or a missing detail to fix. A flight whose trip is still
unresolved is still approvable and logs to AirTrail; its AdventureLog trip record
simply waits until you pick or create a trip.

### A newer email disagrees with something you corrected

Run·dere never overwrites your correction on its own. Open the item: it shows your
value and the new one. Pick one for each field, or type something else, then
**Save & approve**. If you keep yours, the next email that disagrees asks again.

### Trains, buses & ferries keep their real time

Local departure/arrival times are preserved (recovered from the station's
timezone when the document omits one), not collapsed to date-only.

### Events with no listed time

An event with only a date logs as a date-only entry rather than a fake midnight.

### Heavy / strict-CSP pages

If a page blocks the bookmarklet, paste the source or the URL into the Capture
form instead.

### Discovery without SearXNG/Ollama configured

Weather, currency, plugs, and language still generate (the deterministic
tier). Visa, safety, events, and food simply don't produce findings — nothing
errors, those topics are just absent until both services are configured.

## 14 Version & About

The **Administer → About** page shows the running version when you are signed in,
the capture surfaces, the source repository, and the license. The
**dashboard** (the root URL) is the faster day-to-day check: what's next, and
what's moving through the pipeline right now.

