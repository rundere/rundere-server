# Run·dere release notes

<!--
What changed in each version, for the people using Run·dere (SPEC-8 §14, D-234).
The web shows these after an upgrade, the About page lists them all, and the apps
read them from GET /api/v1/release-notes.

How to write a section (the release PR does this; RELEASING.md):
- `## X.Y.Z — YYYY-MM-DD`, newest first. A version that isn't out yet has no date.
- `### For everyone`: what people will notice, in plain words. Not PR titles.
- `### For admins` (only when needed): setup steps, settings, one-time commands.
  Only admins see these.
- One short item per line, starting with "- ". **Bold**, `code` and [links](https://…)
  work; nothing else is rendered.
- A patch with nothing to say: "- Fixes and small improvements."

Run·dere was called Yonder until 4.4.0, so older notes use that name.
-->

## 5.3.0

### For everyone
- **Share a trip with someone on another Run·dere server.** On a trip's **Sharing** tab, make a link for a viewer or a traveller and send it to them. They get their own copy, and it stays up to date. You choose whether a viewer sees notes and booking references, and you can remove anyone at any time.
- **Plan together across servers.** A traveller can propose times, add, change and cancel items, and see the costs they're part of. If two people change the same item, you see both versions before anything is replaced.
- **File a booking on a trip from another server.** In review, pick the trip and press the button that names the server. Nothing is ever sent there by itself. You also get your own Discover and packing list for that trip, which stay on your server.
- **Households.** Under **Settings › Household**, invite the people you live with, and look after those without a login, such as children: their homes, travel details, packing and preferences. A household never opens anyone's trips, inbox or journal by itself.
- **Accounts for your children.** If your server allows it, a household's manager can create an account for someone and help with signing in. The manager can view the trips that account owns, but never its inbox, journal or documents. The person always sees who manages the account, and it can be released when they're ready.
- **Share new trips with your household.** It's off until you choose it, only for trips you make from then on, and to view only. You can take back one trip or all of them.
- **You decide whether your preferences count.** When someone adds you to a trip, your diet, budget and other preferences are used in its plans only after you say yes. On trips you're on already nothing changes, and you can say no there at any time.
- **A second step at sign-in.** Under **Account**, add a code from an authenticator app, and keep the recovery codes somewhere safe. **Who can reach your trips** then lists every person, link and app with access, so you can remove any you don't know.
- **Move to another server, or load an archive.** **Account › Import my data** shows what will be added before anything is written. Loading the same file twice adds nothing.
- **Send a trip as a file.** **Trip file** downloads a copy that someone else can import as a trip of their own.
- **Sharing shows only people you know.** It no longer lists every account on the server. Type a username or email to ask anyone else, and they decide.
- **Trips you push to AdventureLog are now private,** unless you tick **Make it public**. **Trips you pushed before are still public, with addresses and booking references.** Open them in AdventureLog and make private what others shouldn't see.
- **Hotels reach newer AdventureLog servers again.** Recent versions moved where a stay is saved, so pushing one failed. Push the trip again to send the ones that are missing.
- **A Vegas theme.** Neon, a slot-machine tower and fireworks along the foot of the page. Choose it under **Account › Appearance**. Match my next trip can suggest it for places like Las Vegas. The lights stay still if your device asks for less motion.
- **A place link in Source stays there.** It's no longer copied to Map. Older items may still have a copy, so look before you share a trip outside your server.

### For admins
- **Please upgrade.** This release has security fixes, and fixes that keep people's data safe when an account is deleted.
- **Back up first.** Database migrations run on start and can take a moment. An older version can't read the database afterwards: going back takes the old image and the backup.
- **Sharing between servers is off until you turn it on.** Set `TX_LINKS_HOST` to share trips from here and `TX_LINKS_JOIN` to join trips elsewhere. If your server's address changes, guests have to leave and be invited again.
- **You can require a second step from everyone** under **Users › Sign-in security**. Set up your own first, before you make accounts for others, and read [the guide](https://github.com/rundere/rundere-server/blob/main/docs/self-hosting.md#a-second-step-at-sign-in), above all if your server can't send email.
- **What waits when you require it.** Links to other servers that were made with only a password pause. So do household managers and accounts for children made that way in the last 30 days. Whoever made them says they are right under **Account**. Until then a child's account may be closed, so tell families beforehand.
- **Household managers can create accounts** only if you allow it on the Users page. Being an admin gives no access to a household, and being a manager gives no admin rights.
- **People choose their own password.** Someone whose account you create picks a new one on the web before anything opens, the apps included.
- **Single sign-on:** once someone has signed in with it, their old Run·dere password stops working on every address. Keep a way in for when the provider is down.
- **When you unlink someone's login,** the homes and travel details they entered are hidden from admins too.
- **After restoring a backup,** have people check the Sharing tab of their trips: links that were removed since then work again.
- **For app builders:** new `capabilities` are `trip_invites`, `linked_trips`, `share_requests`, `my_trip_preferences`, `household_people`, `households` and `household_accounts`. A refused sign-in can say `mfa_required` and `choose_password`. Today's apps keep working.

## 5.2.1 — 2026-12-22

### For everyone
- **Security fix: your bookings and trips stay separate from other people's on the same server.** In some cases a booking could be filed on another person's trip, or a passenger's name could give someone else access to a trip. Neither can happen now. Check **Who's traveling** on your trips and remove anyone who shouldn't be there.
- **A booking you and someone else both captured now reaches both of your trips.** Before, only the first person's copy was added.

### For admins
- **Upgrade soon if more than one person uses your server.** Afterwards, run `python -m app.cli check-crossed` in the container. It changes nothing, and lists trips and bookings that may have been mixed between accounts, for their owners to check.
- **One database migration (0064)** runs on start and needs no action.

## 5.2.0 — 2026-12-16

### For everyone
- **Cancel a flight, hotel or any other timeline item without deleting it.** Press **Cancel**, add a reason if you like (for example "Airline cancelled it"), and the item stays on the timeline, struck through and marked **Cancelled**. It stops counting towards your plan, budget totals, the map and Next up. **Restore** puts it back exactly as it was.
- **Cancel a whole trip and keep all the planning.** The owner can press **Cancel trip** and give a reason. The trip moves to a new **Cancelled** tab on the Trips page, drops off Home and Next up, and stops collecting new bookings automatically. **Restore trip** brings it back. Nothing on it is deleted.
- **A late cancellation email won't undo your choice.** If you already cancelled an item by hand, a cancellation email arriving afterwards leaves it as it is.

### For admins
- **Apps and agents can cancel too.** The API and MCP tools accept `cancelled` and `cancel_reason` on trips and timeline items, and `GET /api/v1/capabilities` lists `cancellation`. Cancelled items are left out of a trip's snapshot unless a client asks with `?include_cancelled=true`, so older app builds never show one as live. The phone apps don't have Cancel buttons yet.
- **One database migration (0063)** adds the cancellation columns. It runs on start and needs no action.

## 5.1.1 — 2026-12-12

### For everyone
- **The Inbox no longer mentions AdventureLog if you don't use it.** A booking that starts or joins a trip now names that Run·dere trip.

### For admins
- **Your Inbox, Home and trips list are your own.** Someone who lets admins look (support access) no longer fills them with their trips and captures. Turn on **Shared with me for support** on the Trips page to see those trips, read-only. A trip's "waiting in Inbox" link still shows its captures. The apps can ask for them with `GET /api/v1/trips?support=true`.

## 5.1.0 — 2026-12-11

### For everyone
- **A map for each trip.** The trip page has a Map tab with everything on the timeline. Filter it by person to see where each of you will be.
- **Day view.** Open one day of a trip as an hour grid, to see how the day fits together.
- **Proposed times.** A time can be proposed before it's firm. Proposals show as Proposed, with who suggested them, to everyone who can edit the trip, and any of them can make one firm. People a trip is shared with to view only see just the firm times. When an AI assistant plans through Run·dere, its times are always proposals.
- **Travel themes that change.** Under Account → Appearance, choose Surprise me for a different theme every day or week, or Match my next trip to take the theme of your ongoing or next trip. There's also a new Work theme for work trips.
- **Booking prices go to Costs.** When a confirmation shows a price, review shows the total, what's paid and what's still due. Approve it and the trip's Costs get a Plan line, and an Actual for what was paid. When one fare covers several flights, each flight gets an equal share.
- **Everyone's preferences, combined.** Discover plans with the dietary needs, allergies and budgets of everyone on a trip, not just yours.
- **Your people stay yours.** The travellers you add are yours. Other people see them only on trips you share with them, and adding a guest by name makes your own.
- **More in the apps.** On iPhone and Android you can edit your discovery and packing profiles, your inventory, bags and templates. You can also delete, share and hand over a trip, edit, lock and re-run Discover findings, and see the Inbox for a trip.
- **A trip is over when its last day is.** Once the last timeline item on its final day is done, the trip moves to past trips.
- **Only a trip's owner can delete it.**

### For admins
- **Database migrations run on start.** Back up first as usual. Each existing traveller is given an owner: the person linked to it, else the owner of the earliest trip it's on. A guest on no trip and linked to nobody is visible only to admins.
- **New accounts' theme.** Account → Appearance → "New accounts start with" sets it, and can be Surprise me or Match my next trip.
- **Match my next trip uses AI when it's on** to suggest each trip's theme from its destinations and months (never people's names or notes). Without AI there's no suggestion: it uses a theme someone set on the trip, else the person's own fallback theme.
- **Skills over MCP.** AI assistants connected to `/mcp` can read Run·dere's research kits and guides, including a new itinerary kit.
- **The apps ask the server what it supports.** `/api/v1/auth/methods` lists the new features, including `booking_costs`, `review_state`, `review_can_edit`, `traveller_marks`, `traveller_scope` and `discover_languages`.
- **Demo servers:** run `python -m app.cli demo-seed --replace` once after upgrading, so the sample data shows 5.1.

## 5.0.4 — 2026-11-24

### For everyone
- Fixes and small improvements.

### For admins
- **The apps can tell this server lets them create trips and manage travellers.** `/api/v1/auth/methods` now lists `trip_create` and `trip_roster`, so the iOS and Android apps offer those features without checking the version number.

## 5.0.3 — 2026-11-24

### For everyone
- **Already on someone's trips? Ask to be linked.** If the name you type when you sign up is already a traveller here, Run·dere asks whether that's you. Say yes and an admin is asked to link your account; you can carry on in the meantime.
- **A trip you create is only yours.** A new trip now has you on it, not the server's owner.
- **Plan trips from the apps.** The iPhone and Android apps can now create a trip and add or remove who's travelling, once they're updated.

### For admins
- **Linking an account to a traveller by name works.** Typing the name of a traveller who's already on the roster now links them, instead of failing with an error.
- **Give a trip guest an account.** Untick **Placeholder guest** for them under Manage travellers, then link the account on the Users page.
- **Link requests.** When someone asks to be linked, you get an email and a notification with their username, and Users shows **Link** and **Dismiss**. Link also turns a placeholder guest into a full traveller. The person is emailed either way, and gets no access to that traveller's trips until you approve.
- **Check trips made before 5.0.3.** New trips used to put the server owner's traveller on them, whoever created them, which let the owner edit them. Existing trips aren't changed: look at each trip's travellers and remove anyone who shouldn't be there.
- **More for Claude and other MCP agents.** They can create trips and manage who's travelling, edit costs, budget lines and packing items, change the trip currency, refresh rates, and duplicate or delete journal entries and files.
- **A database migration runs on start.** Back up first as usual.

## 5.0.2 — 2026-11-18

### For everyone
- **Captured events keep their whole venue.** An event from an email or calendar now shows the venue's name and its full address on your timeline, not just the city.
- **Events have a Venue name and an Address.** When you add or edit an event there are now two fields, the same as hotels and restaurants have.
- **Captures include the state and postcode.** Review shows State / region and Postcode for every place, so you can tell one Arlington from another.
- **Discover finds the right town.** Discover now uses each booking's map pin, so a town that shares its name with one in another state is no longer researched in the wrong place.
- **Changing an activity's type keeps what you entered.** Switching an Event to a Tour (or any other type) keeps its name, time, place and notes. Switch back and the rest comes back too.

### For admins
- **Existing events keep their short venue** until someone edits them. To clear a wrong city from Discover, run Discover again on the trips it affects.

## 5.0.1 - 2026-11-17

### For everyone
- **The Places map stays where you are.** Picking a list, a kind or a search on the Map tab now filters the pins without zooming you back out.
- **Long template names no longer stop a packing list.** A list made from several templates with long names is created as normal.
- **The import preview matches the import.** If you renamed a list made by an earlier import, the preview now shows the list your places will really go into.

### For admins
- **Upgrading straight from 4.x?** Everyone now sees the 5.0.0 notes as well as this one, because they hold the upgrade steps.
- **Turning AI on after 4.x:** set `TX_AI_URL` and `TX_AI_MODEL_CHAT` as well as `TX_AI_ENABLED=true`. An old `TX_OLLAMA_URL` only carries over if you had set it yourself.
- **Settings → AI** now counts the captures waiting to be filled in by hand correctly.
- **A failed AI call no longer saves the AI server's address with the capture.** It is in the server log instead.
- **Without Photon,** the server no longer checks every map pin at each start.
- **Demo servers** change theme every day, show more kinds of sample booking in Review and file the sample places into lists. Reseed with `python -m app.cli demo-seed --replace` after upgrading.

## 5.0.0 — 2026-11-17

### For everyone
- **Pick your travel theme.** Choose Desert, Coast, Forest, Metro or Winter under Account → Appearance on the web, or Settings → Appearance in the app. Each has a light and a dark look and an optional landscape along the bottom of the screen, and your theme follows you to every device.
- **Packing starts from what you own.** Answer a short questionnaire under Settings → Packing profile and Run·dere sets up your gear, your bags and your packing templates. Everyone answers it once before making new packing lists.
- **See what fits in your bags.** Choose the bags for a trip and Run·dere shows how full each one is, and warns you when one is over.
- **Tell Discover which food you like.** In your Discovery profile, mark each cuisine Like, Neutral or Don't like. Food suggestions now follow your likes too.
- **Choose what goes in a trip PDF.** Export PDF asks what to include: times, addresses, maps, booking details, your packing list and your Discover research. Leave out the private parts before you share it. Airports and places on the map now print with their address.
- **Search on the Places map.** Searching on the Map tab zooms to the matching pins.
- **Places search helps as you type.** Start with `kind:`, `list:`, `city:` or `country:` and pick from the suggestions, or tap a chip under the search box.
- **Import places from a spreadsheet.** Places → Import a file takes a CSV, and there's a template to start from. You see a preview before anything is saved, and importing the same file twice adds nothing new.
- **Your Places lists in the apps.** On iPhone and Android you can see and edit your lists, and choose a list when you save a place.
- **Download your data.** Account → Export my data gives you a zip of your trips, places, journal and profiles, with the files you uploaded. It's kept for 7 days.
- **Delete your account.** Account → Delete my account locks your account straight away and deletes it 7 days later. Until then you can sign in on the web and cancel. If you share trips, you choose who takes each one over.
- **Fill in a booking by hand.** When Run·dere can't read an email or file, review shows the original next to the form so you can copy the details across.
- **Signing out of the web ends that session.**
- **What's new.** After each upgrade you see a short note like this one, once. The About page keeps them all.

### For admins
- **Apps ask the server what it supports.** `/api/v1/auth/methods` lists the features this server offers, so the apps only show what works here.
- **AI is now off unless you turn it on.** Set `TX_AI_ENABLED=true` to keep reading booking emails and running Discover's research with AI. Point `TX_AI_URL` at Ollama or any OpenAI-compatible server (LiteLLM, vLLM, a cloud provider) and set `TX_AI_MODEL_CHAT`. A `TX_OLLAMA_URL` you set yourself is still read in 5.0, with a warning; the built-in default is not, so if you never set it, set `TX_AI_URL` and `TX_AI_MODEL_CHAT` or AI stays off.
- **Settings → AI** shows what AI is used for, any configuration problems, a connection test and a log of calls (never their content).
- **Tell everyone to retake the packing questionnaire** (Settings → Packing profile). Packing lists can't be generated until they do.
- **Database migrations run on start.** Back up first as usual.
- **Keep the export folder out of backups.** People's archives wait in `TX_EXPORT_DIR` (default: `exports/` in the artifacts folder) for 7 days. Each is a person's whole record with no password; see the self-hosting guide.
- **Deleting accounts.** People can delete their own account, and you can delete someone else's from Users → Delete account…, by typing its username after entering your own password again. Either way it is locked at once and deleted after 7 days; the web can't shorten that. `python -m app.cli delete-account <username>` does the same from a shell, with `--dry-run`, `--now` and `--cancel`. The last active admin can't be deleted, and `python -m app.cli make-admin <username> --revoke` won't remove the last one unless you add `--force`.
- **Admin pages need a web sign-in.** Users and the server settings (mail, notifications, AI) open only from the web or through your trusted sign-in proxy, never with an app's token. The apps already open them in the browser.
- **Deleted accounts and your backups.** A deletion can't reach your database backups, server logs or the single sign-on provider; see the self-hosting guide.
- **Addresses for older map pins:** after the first start, the server fills in the addresses of map pins made before 5.0 as soon as your geocoder (Photon) answers; if Photon isn't set up or is down, it tries again at the next start. To do it by hand: `python -m app.cli locate-activities`.
- **The image installs exactly the locked dependencies** (`uv.lock`, hash-checked) on Python 3.12, the version the tests run on.
- **A stricter Content Security Policy:** pages now load only the server's own scripts. A reverse proxy that injects scripts into pages will find them blocked.

## 4.13.6 — 2026-11-07

### For everyone
- Groundwork for the Android app. Nothing changes on the web.

### For admins
- The server's API contract is now checked against the Android app's, as it already was for iOS.

## 4.13.5 — 2026-11-05

### For everyone
- A saved place whose address is a house number on a street now gets its map pin.

## 4.13.4 — 2026-11-05

### For everyone
- **Times show where they happened.** Journal entries show the time in the zone they were written in, and times keep their UTC offset everywhere.
- Groundwork for signing in from the Android app.

## 4.13.3 — 2026-10-31

### For everyone
- **Notebook.** Journal and Places sit together under a Notebook label in the sidebar.
- The demo server has sample saved places.

## 4.13.2 — 2026-10-30

### For everyone
- Fixes for pushing a trip to AdventureLog, and for splitting a road trip into legs.

## 4.13.1 — 2026-10-30

### For everyone
- Fixes found at launch: the traveller roster, stays with dates but no times, renaming yourself, and journal titles.

## 4.13.0 — 2026-10-29

### For everyone
- **The Places map.** A Map view on the Places page shows your saved places, in clusters that open into pins as you zoom in.
- **Pins from addresses.** A saved place with an address but no pin gets one from its address.

## 4.12.13 — 2026-10-26

### For everyone
- A saved place's address saves as you change it, and can place its pin.

## 4.12.12 — 2026-10-26

### For everyone
- **The Places page.** One search box over all your saved places, with chips like `must`, `kind:restaurant` and `city:Lisbon`, and four views: Unsorted, Atlas, Lists and All. Each place opens in a panel with everything about it.
- **Support access is yours to give.** Admins no longer see your data by default. Under Settings → Account, "Let admins look" gives them read-only access for 24 hours, 7 days or until you turn it off, and you see each day they looked.
- **Your journal is closed to admins**, always.
- The Capture page is now the **Capture Hub**.

### For admins
- Admins lose their standing access to other people's data. Anyone who shared with admins keeps a read-only grant and sees a one-time note about the change.
- Admins can no longer set someone else's password or email; reset links go to the person.
- If you skipped it at 4.12.11, run `python -m app.cli places-backfill` once.

## 4.12.11 — 2026-10-25

### For everyone
- **New accounts are private.** Admins see only the trips you put them on until you opt in under Settings → Account.
- **Local accounts need an email**, for password resets. You'll be asked for one at your next visit if yours has none.
- **Saved places become a library.** A place stays saved after you add it to a trip, and can go on any number of trips. Places gain a to-do, *must* or *someday*, and the date you went.
- Places shared from a Maps app reach Saved Places reliably.

### For admins
- Run `python -m app.cli places-backfill` once after upgrading.

## 4.12.10 — 2026-10-23

### For everyone
- **Forwarded emails are picked up again.** Since 4.11.0 some mail servers' messages were skipped.
- **A Maps link no longer wipes the activity form.** It fills only what's empty and never changes a type you chose.
- **Trip items can wait for a date.** Directions without a date are kept, wait in the Inbox, and show on the trip under "Date not set".
- Readable time zones, a country picker for nationality, and clearer home and packing profiles.

### For admins
- The CLI-made API token is retired: switch scripts to a personal API token (Settings → API keys).
- New image name: `ghcr.io/rundere/rundere-server`.
- The server checks its data folders are writable before it starts, and says how to fix them.
- Settings → Server mail can read the inbox now, and an hourly alert fires if forwarded mail is still waiting.

## 4.12.9 — 2026-10-19

### For admins
- The image runs as your own user id with a writable home folder.

## 4.12.8 — 2026-10-19

### For admins
- Security review: secrets and configuration are checked at start, and the image is unprivileged and production-only.

## 4.12.7 — 2026-10-19

### For everyone
- Security review: tighter sign-in pages, safer handling of links and pasted content, and a strict browser security policy.

## 4.12.6 — 2026-10-19

### For everyone
- **Sign-in is required by default.**
- Security fixes, including one where a visitor who wasn't signed in could see trip names on the capture page.

### For admins
- Sign-in is now on unless you turn it off with `TX_AUTH_REQUIRED=false`.

## 4.12.5 — 2026-10-15

### For admins
- Security: the PDF library is upgraded to fix eight known vulnerabilities.

## 4.12.4 — 2026-10-15

### For everyone
- **A public About page**, with how to get the app, linked from every signed-out page.

## 4.12.3 — 2026-10-15

### For admins
- A demo server keeps no request log.

## 4.12.2 — 2026-10-15

### For everyone
- The timeline's line no longer runs through an opened item.

## 4.12.1 — 2026-10-15

### For everyone
- **Dark by default.** The web app starts dark when you haven't picked a theme.

### For admins
- Demo servers hide the controls they would refuse.

## 4.12.0 — 2026-10-14

### For everyone
- **Roles on a trip.** You see whether you own a trip, travel on it or only view it, and a view-only person sees the trip without edit controls.
- **A new timeline**, with the next thing lit up.
- **The Inbox.** Review becomes the Inbox, and Capture is reachable from every page.
- **Refine Discovery** from its own tab.
- The Apple Watch can show what's next.

### For admins
- A read-only demo server mode, with sample trips that roll forward each night.

## 4.11.1 — 2026-10-14

### For everyone
- Edit a trip from the pencil on its card; delete only from inside the trip.
- The Capture page shows your connected iPhones and AI assistants.

### For admins
- Saved notification targets can be edited.

## 4.11.0 — 2026-10-14

### For everyone
- **Capture files.** Drop in a PDF, a calendar file (.ics) or an email file (.eml).

### For admins
- Admin notifications when a service fails, starting with Pushover.
- A daily sweep removes old files, raw captures and mailbox copies after 12 months.
- The email inbox only touches mail sent to a forwarding (plus) address.

## 4.10.0 — 2026-10-13

### For everyone
- **Exchange rates are fixed per trip and date**, so costs don't silently change.
- Start Discovery from the iPhone app and watch its progress.

### For admins
- Emails and attachments are scanned (ClamAV and PDF checks) before they're read.

## 4.9.4 — 2026-10-13

### For everyone
- Signing in from the iPhone app no longer needs any setup.

## 4.9.3 — 2026-10-13

### For everyone
- **Taxi** is a way to get around, and you can choose an item's kind in review.

## 4.9.2 — 2026-10-13

### For everyone
- A taxi to the airport lands on the right trip, and the trip is pre-selected.

### For admins
- Settings → Server mail, with verified TLS for sending mail.

## 4.9.1 — 2026-10-13

### For admins
- The email inbox verifies the mail server's certificate.

## 4.9.0 — 2026-10-13

### For everyone
- **Forward booking emails.** Each person gets a forwarding address, and mail sent there is read within moments.
- Better weather in Discover.

## 4.8.2 — 2026-10-12

### For everyone
- Linking a capture to a trip, or changing a trip's dates, re-checks captures waiting in the Inbox.
- Costs opens on the plan before a trip starts.

## 4.8.1 — 2026-10-12

### For everyone
- The costs dialog closes after you save, and Plan and Actual both show on the web.

## 4.8.0 — 2026-10-12

### For everyone
- **A Costs tab** on every trip.
- **Your own connections.** AirTrail and AdventureLog are connected per person under Settings → Connections, not for the whole server.

## 4.7.2 — 2026-10-12

### For everyone
- **Trip costs.** Plan a budget, record what you spent, and settle up between travellers.

## 4.7.1 — 2026-10-08

### For everyone
- "Next up" shows the soonest moment, not a multi-day item.

## 4.7.0 — 2026-10-04

### For everyone
- **Saved places.** Share or paste a Google or Apple Maps place link to save it for later. AI assistants can save places too.

## 4.6.1 — 2026-10-02

### For everyone
- Fixes for the new design: stale styles, trip tab widths and capture tabs.

## 4.6.0 — 2026-10-02

### For everyone
- **A new look.** The design system arrives: new colours and fonts, a sidebar, trip cards and a Next-up card on Home.
- **A rebuilt Capture page**, with a guide for each way to capture and a working bookmarklet.
- No Discovery on trips that are already over.

### For admins
- AirTrail and AdventureLog writes are admin-only for now.

## 4.5.2 — 2026-09-28

### For admins
- The server stays up under a flood of requests, and rows with no owner are closed off.

## 4.5.1 — 2026-09-27

### For everyone
- Currency fixes in Discover, and a wider Discovery page.
- The iPhone app shows trip maps and can capture straight into a trip.

## 4.5.0 — 2026-09-27

### For everyone
- **Discovery 2.0**, with recorded pronunciation for phrasebook phrases.

## 4.4.0 — 2026-09-27

### For everyone
- **Yonder is now Run·dere**: a new name, logo and design.

## 4.3.3 — 2026-09-27

### For admins
- Single sign-on fixes: account lookup, linking a traveller, and per-host sign-in.

## 4.3.2 — 2026-09-26

### For everyone
- The trip PDF has its map on page one, with flights in an appendix.

## 4.3.1 — 2026-09-26

### For everyone
- More activities are found on the map, and map tiles are kept between restarts.

## 4.3.0 — 2026-09-26

### For everyone
- **Road trips and maps.** Activities get map pins and links, drives get routes, and the trip PDF has maps.

## 4.2.1 — 2026-09-26

### For everyone
- **The iPhone and iPad app**: edit trips, write in your journal and review captures.
- Maps directions no longer get stuck in review.

## 4.2.0 — 2026-09-26

### For everyone
- **Connect Claude and other AI assistants** to your trips, with sign-in through the server.
- Share trips, and act on captures from the app.

## 4.1.2 — 2026-09-25

### For everyone
- "Log approved" logs only your own approved captures.

## 4.1.1 — 2026-09-25

### For everyone
- The same Settings sidebar on every settings page.

## 4.1.0 — 2026-09-25

### For everyone
- **Settings** replaces the Administer links.
- **Your own email and password**, changed by you.
- **Tag trip items with who they're for.**
- **Profiles are per person**: home, packing and Discovery profiles belong to each traveller.

### For admins
- Admins can manage profiles on someone's behalf.

## 4.0.0 — 2026-09-24

### For everyone
- **Accounts.** Sign-in, and each person sees their own trips.
- **The iPhone app**, an API and an MCP server for AI assistants.
- **The trip PDF**, a printable itinerary.
- **The travel journal.**
- **Apple Maps directions**, and car, transit and walking routes.
- Editable exchange rates, based on your home currency.

## 3.9.2 — 2026-08-26

### For everyone
- **Bag inventory.** Keep a list of your real bags and their sizes, and assign packing items to them.

## 3.9.1 — 2026-08-26

### For everyone
- Packing rows are readable on a phone again.

## 3.9.0 — 2026-08-25

### For everyone
- **Edit packing lines.** Change quantities and names, choose backpack, carry-on or checked, and add your own items. Your edits survive a re-generate.

## 3.8.1 — 2026-08-24

### For everyone
- A dashboard on the home page.

## 3.8.0 — 2026-08-22

### For everyone
- **Two-way AdventureLog sync.** Push trip items and findings to AdventureLog, and pull its transport and lodging into your timeline.

## 3.7.0 — 2026-08-22

### For everyone
- Phrasebooks for national languages that weren't covered, and local phrases that don't vanish when a search comes back thin.

## 3.6.3 — 2026-08-22

### For everyone
- Languages that are widely spoken but not official (French in Morocco) show with their phrasebooks, and Arabic has a phrasebook.

## 3.6.2 — 2026-08-22

### For everyone
- Discovery retries a slow search, and smaller towns still get things to do.

## 3.6.1 — 2026-08-22

### For everyone
- Discovery keeps its findings when a re-run comes back empty.

## 3.6.0 — 2026-08-22

### For admins
- Phrasebooks and the regional language map can be edited in the admin.

## 3.5.1 — 2026-08-22

### For everyone
- Big festivals during your trip show up in Events again.

## 3.5.0 — 2026-08-22

### For everyone
- **Regional languages**: Kannada in Bengaluru, Catalan in Barcelona, Welsh in Cardiff. Hindi has a phrasebook.

## 3.4.1 — 2026-08-22

### For everyone
- Language fixes: countries with no official language, and your own language picks survive a re-run.

## 3.4.0 — 2026-08-22

### For everyone
- **Local phrases**: how people in a city actually greet and talk, with sources.

## 3.3.0 — 2026-08-21

### For everyone
- **Safety and getting around** in Discovery, and map links on the timeline.

## 3.2.4 — 2026-08-21

### For admins
- Adding a packing item in the admin works again.

## 3.2.3 — 2026-08-21

### For everyone
- The trip page gets collapsible sections, a sticky jump bar and a filter.

## 3.2.2 — 2026-08-20

### For everyone
- Events stick to your trip's dates, and food research includes breweries and distilleries.

## 3.2.1 — 2026-08-20

### For everyone
- Events list real named events and holidays; food always includes drinks; packing knows the climate and says why each item is there.

## 3.2.0 — 2026-08-19

### For everyone
- **Discovery researches with AI**: food and drink, and events and activities, from a Discovery profile of what you like. It runs in the background.

## 3.1.3 — 2026-08-17

### For everyone
- Weather shows for trips more than two weeks out, blending the forecast with a seasonal estimate.

## 3.1.2 — 2026-08-16

### For everyone
- The packing profile has its own page.

## 3.1.1 — 2026-08-16

### For everyone
- The packing profile is a proper form.

## 3.1.0 — 2026-08-16

### For everyone
- **Packing plans.** A packing list built from your trip's places, length, weather and activities, with laundry tasks instead of 14 of everything.

## 3.0.2 — 2026-08-15

### For everyone
- Collapsible timeline days and Discovery topics, Re-run per topic, and a language picker.

## 3.0.1 — 2026-08-14

### For everyone
- Hand-entered places are found on the map, and you can leave a place out of Discovery.

## 3.0.0 — 2026-08-14

### For everyone
- **Discovery.** Yonder researches a trip for you: plugs, weather, currency (with a calculator) and languages, held for you to review.

## 2.3.1 — 2026-08-13

### For everyone
- Push to AdventureLog sends the trip's flights, lodging and notes, with coordinates.

## 2.3.0 — 2026-08-11

### For everyone
- A new journey creates a Yonder trip as well as an AdventureLog one.

## 2.2.2 — 2026-08-11

### For everyone
- The two legs of a round trip land on the same trip.

## 2.2.1 — 2026-08-10

### For everyone
- Car rentals and ferries reach AdventureLog.

## 2.2.0 — 2026-08-10

### For everyone
- **Approved captures land on your Yonder trip's timeline.**

## 2.1.3 — 2026-08-10

### For everyone
- Review uses the whole width of a wide screen, and a capture links itself when only one trip fits.

## 2.1.2 — 2026-08-10

### For everyone
- **Pick the trip in review**, for AdventureLog and for Yonder.

## 2.1.1 — 2026-08-10

### For everyone
- A flight whose trip can't be worked out no longer gets stuck in review.

## 2.1.0 — 2026-08-09

### For everyone
- **Push a trip to AdventureLog**, and open it there from the trip page.

## 2.0.1 — 2026-08-09

### For everyone
- Fixes for home profiles and the travellers list.

## 2.0.0 — 2026-08-09

### For everyone
- **Trips in Yonder.** Trips and their timeline live in Yonder itself.

## 1.2.0 — 2026-08-09

### For everyone
- **Capture from the web.** A capture page and a bookmarklet turn booking pages, emails, calendar invites, PDFs and Google Maps directions into trip records for AdventureLog and AirTrail.
- Correct time zones for trains, buses and ferries.
- An About page.
