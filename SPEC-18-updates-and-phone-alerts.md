# SPEC-18 — Updates and phone alerts

Status: **proposed 2026-12-31; agreed by merging. Nothing here is built.**
Release: the one after 5.3. Flight alerts (§9) come in a later one.

## 1. Why

Someone who is asked to view a trip, or whose flight is moved by the person they travel
with, finds out only when they next open Run·dere. Two things fix that: a list of what
changed, and an alert on the phone.

**Why a relay.** Apple and Google accept alerts for an app only from whoever holds that
app's keys. A key given to every self-hosted server would let any of them send as
Run·dere, so it would soon be revoked. One small service holds the keys and passes alerts
on. Home Assistant and Bitwarden do the same for their self-hosted servers. An app can't
do this by itself: iPhones and Android phones both decide when an app may wake to check,
which can be hours later.

**Not in this release:** flight changes (§9), check-in and time-to-leave reminders
(YONDER-248, scheduled on the phone), costs, the journal, and changes to trips hosted on
another server, which arrive 1 to 6 hours late (SPEC-14 §6.3).

## 2. Decisions

- **D-304 — Everyone gets an Updates list.** On the web and in both apps, with an unread
  count. It works on every server and needs nothing outside it. Phone alerts and the
  email summary are copies of it, never the only place something is said.
- **D-305 — Phone alerts go through one relay, for every self-hosted server.** Amends
  SPEC-4's "no external/APNs push, ever". The project runs the relay away from anyone's
  Run·dere server. The maintainer's own server uses it like any other, so there is one
  system to look after.
- **D-306 — Only the phone can read an alert.** The server encrypts the text with a key
  that only it and that phone have. The relay, Apple and Google carry it unread.
- **D-307 — Off until an admin turns it on, then off until each person does.** A server
  that never turns it on never contacts the relay.
- **D-308 — The relay keeps as little as it can.** No names, usernames, list of servers,
  alert text or history of alerts. Losing its whole database loses nothing that the
  phones can't set up again.
- **D-309 — The phone registers with the relay. A server never does.** The app gives its
  server a send address that reaches that one phone and nothing else. A server needs no
  account, id or secret at the relay, so the public code holds only the relay's web address.

## 3. What makes an update

| What happened | Who is told |
|---|---|
| Someone asks to share a trip with you | You |
| Someone accepts your request | You, the trip's owner |
| You're added to a trip, or it's shared with you | You |
| You're taken off a trip | You, with the name it had, and no link |
| An item's time, place or booking changes, or it's added or cancelled | The owner and travellers. If the item is for some of the travellers, only they and the owner |
| The trip's dates change, or it's cancelled or brought back | The owner and travellers |

- **Never your own change.** A change by a connected assistant or a phone counts as the
  person it acts for.
- **Never a decline.** The person who asked can't tell a "no" from no answer (D-285). For
  the same reason, sending never happens inside the request that asks, so how long it takes
  tells them nothing.
- **Never what you can't see.** Access is checked with `app/scope.py` when the update is
  made, when it is sent and when the list is read. If you lose access to a trip, its
  updates go too, except the one that says so.
- **Someone waiting for an owner's agreement** (`awaiting_owner`, SPEC-16 §6) is told
  nothing.
- **Viewers** are told about sharing, not about each change.
- **Work the server does by itself** makes no update: finding a place on the map, an
  upgrade, a re-run of research. Notes, proposed times, packing and Discover don't either.
- **Grouping.** Changes to one trip wait until it has been quiet for 5 minutes, or 30 at
  most, and arrive as one: "Ana changed 3 things on Lisbon". Undoing a change in that time
  leaves nothing. Sharing isn't held back.
- Kept for 90 days.

## 4. On the server

- **Table `updates`:** who it is for, the kind, the trip and item (soft links), who did it,
  what changed as fields rather than a sentence, when, and when it was read. The words are
  made when it is shown. It is registered in `app/ownership.py`: left out of the export,
  deleted with the account, and the person who made the change is unlinked when theirs goes.
- **Table `phones`:** whose it is, iPhone or Android, the phone's send address and
  its key (both encrypted, D-151), a name such as "Ana's Pixel", and when it was last used.
  At most 10 for one person.
- **API:** `GET /api/v1/updates`, `POST /api/v1/updates/read`, `GET` and `PUT
  /api/v1/me/alerts` for what to be told about, and `POST` and `DELETE /api/v1/me/phones`.
- **Capabilities:** `updates` always. `phone_alerts` only once an admin has turned it on,
  with the relay the server uses. Without it an app shows no switch and never asks
  for permission.
- **Each person chooses,** separately, Sharing and Trip changes, and can mute one trip.
- **Email summary:** off by default, once a day, only if there is something new, and only to
  an address known to be theirs. It names trips and counts changes. It never mentions share
  requests (D-285).
- **A demo server** has the list and no phone alerts or email (D-198).

**A phone is removed** when its sign-in ends for any reason: signing out, a new password, a
required second step (D-287), or the account being disabled or deleted. The server forgets
the send address and tells the relay to end it. Signing out in the app also ends it at the
relay directly, so it works when the server can't be reached. The page that
lists who can reach your trips shows phones too, with Remove.

## 5. How an alert travels

1. **The admin turns it on** under Settings › Notifications. The page says what the relay
   will see (§7). Nothing is sent to the relay, and there is nothing to sign up for.
2. **A person turns it on in the app,** which only then asks the phone for permission. The
   app gives the relay the phone's Apple or Google token, and the relay sends a one-time
   code to that token. The app returns it, which proves the token is real and its own.
3. The relay answers with two random 256-bit secrets, made for this one server on this one
   phone:
   - a **send address**, which can only send to this phone, or end itself;
   - a **manage secret**, which stays on the phone and can replace the token or end the
     address.
4. The app makes a new 256-bit key and gives it, with the send address, to its Run·dere
   server over their usual connection. The relay never sees the key, and the server never
   sees the token or the manage secret.
5. **To send,** the server encrypts the text for each phone and posts it to the relay with
   the send address and a time after which it is pointless.
6. The relay adds the token, passes it to Apple or Google and forgets the alert.
7. The phone unlocks the text and shows it. If it can't, it shows "Something changed on one
   of your trips".

- **Where a server sends:** only to its own relay setting (§11), never to an address an app
  names, so an app can't make a server call something else (D-152). The app reads the relay
  from its server and accepts only those in §10.
- **Encryption:** AES-256-GCM with a new nonce each time, bound to the send
  address, so an alert can't be passed off as another server's. The text is padded to one
  of a few sizes, so its length says little. It carries its own id and time. A phone
  that gets one twice, or a day late, shows the general text.
- **Several servers on one phone:** each has its own address and key. When there is more
  than one, the alert names the server, and tapping it opens the trip there.
- **A phone that was off** may get only the latest alert, because Apple stores one for each
  app. So each alert makes sense alone, and opening the app loads the whole list.
- **What it says:** the trip's name, who and what changed. Never a booking reference,
  address, cost or note. "Hide details" sends the general text only. Apple's rule 4.5.4
  says alerts should not carry sensitive personal information, and encryption isn't an
  exception to it.

## 6. The relay

### 6.1 Limits and abuse

A server can reach only phones that gave it a send address, so it can't send to strangers.
What is left is someone flooding the relay, or a leaked send address.

| Limit (starting values) | |
|---|---|
| Alerts to one send address | 100 a day |
| Alerts to one phone, from all its servers | 200 a day |
| Registrations from one network address | 20 a day |
| Alerts from one network address | 5,000 a day; more for a known sender (§10) |
| Size of one alert | 3 KB, under Apple's and Google's 4 KB |

- **The limit on each phone comes first.** The network ones only stop floods. They are loose
  because many people can share one address, such as at an airport or behind a phone
  company.
- Over a limit, the relay says so and when to try again, and the admin sees it.
- **A leaked send address** can't be used to write a readable alert without the phone's key.
  It can only repeat the general text, up to the limit. Turning alerts off and on in the app
  ends it and makes a new one. So does signing out.
- **Fake registrations** need a token that receives the one-time code, so an invented one
  gets nothing and is dropped after 10 minutes. App Attest (Apple) and Play Integrity
  (Google) could also prove that the genuine app is asking. They are left out at first:
  each is one more service to depend on and one more thing Apple or Google sees. The app
  sends its version, so they can be required later if there is real abuse.
- **Blocking:** the operator can end a send address or block a network address. There is no
  server to block. That is the price of having no server accounts, and a server that
  misbehaves annoys only people who chose it, who can turn it off.
- A send address goes as soon as Apple or Google says that the app is gone, or after 6
  months in which the app hasn't checked it. The app checks about once a week, and makes a
  new one if it is missing.

### 6.2 Where it runs

Away from anyone's Run·dere server, on an account of the project's own.

| | Serverless (Cloudflare Workers with D1) | A small VPS (Hetzner) |
|---|---|---|
| Price | $0 up to 100,000 requests a day, then $5 a month | About €5.50 to €6.50 a month with IPv4, before tax and backups |
| Upkeep | No machine to patch | System updates, certificates, monitoring |
| Talks to Apple | Reported to work, **not proven by us** | Yes, with an ordinary HTTP/2 library |
| Where data is | Stored in the EU, handled anywhere (§6.6) | Stored and handled in the EU |
| Moving away | The storage and entry points are rewritten | The container moves as it is |

**Proposed: serverless, if it passes one test first.** Apple accepts only HTTP/2.
Cloudflare's documentation doesn't promise that for outgoing calls. A developer reports
that the same code fails on their own computer and works once deployed
([workerd #4841](https://github.com/cloudflare/workerd/issues/4841)). So the first step of
the build is a throwaway Worker that sends one real alert to a real iPhone. If that fails,
or the 10 ms of processor time each free request gets isn't enough, use the VPS.

At the free limit, 1,000 servers could each send about 100 alerts a day. Prices were read
on 2026-12-31: Cloudflare's from its own page, Hetzner's from a price tracker.

### 6.3 What it costs, and who pays (proposed)

- **Apple:** nothing for each alert. It needs the developer membership ($99 a year), which
  the iPhone app already has.
- **Google:** Firebase Cloud Messaging is listed as no-cost.
- **Self-hosters:** free, within §6.1's limits. No billing is built. If it ever costs real
  money, lower limits or a charge is a new decision, announced well before.
- The larger cost is time: outages, abuse, questions, and Apple and Google
  changing their rules.

### 6.4 When it is down

- Run·dere carries on. The Updates list and email don't use the relay. Alerts can't be
  turned on for a new phone until it is back.
- The server tries again after 1, 5 and 15 minutes, then hourly until the alert is
  pointless: a day for trip changes. Sending never holds up a page or a save.
- After an hour of failures the admin is told, once, through the alerts in D-197. Settings
  shows when an alert last got through.
- Something outside the relay's own host checks it and tells the operator.
- If the project ever stops running it, that is announced at least 90 days before. Phone
  alerts then stop and nothing else does.

### 6.5 Its keys and its code

- The Apple key is limited to `app.rundere.ios` and to production. The Google account can
  only send messages. Both live in the host's secret store, never in a repository, an image
  or a log. Each can be replaced without an app update.
- **Its code is public**, in a repository of its own (proposed: `rundere/rundere-relay`), so
  anyone can check §7.
- `TX_PUSH_RELAY_URL` names another relay, for someone who builds and publishes their own
  apps. The published apps use only relays on the project's domain (§10), whatever a server
  says.

### 6.6 One place, for the whole world (proposed)

**Speed isn't a reason for more than one place.** An alert is one small message, and
crossing the world adds a fraction of a second. Home Assistant sends the alerts of all its
users through one region, in the United States
([firebase.json](https://github.com/home-assistant/mobile-apps-fcm-push/blob/main/firebase.json)).

**Residency is a reason to choose the place with care.** Trips, bookings and names never
leave each person's own server in a form the relay can read. What the relay handles is in
§7, and some of it is probably personal data even so.

- **Stored in the EU, for everyone.** One set of rules to follow, and a strict one. It is no
  promise that somebody else's local law is met: a server's admin decides whether to turn
  phone alerts on, and the page they do it on says where the relay is.
- **Decide before the build.** A D1 database can be kept in the EU only by saying so when it
  is made
  ([Cloudflare](https://developers.cloudflare.com/d1/configuration/data-location/)). Moving
  later means a new database, which phones fill again by themselves (§6.1).
- **Stored in the EU isn't handled only in the EU.** On Cloudflare the code runs near whoever
  calls it, so a token and network address can be read for a moment elsewhere. Keeping that
  in one region needs Regional Services, an add-on to Cloudflare's Enterprise plan. A VPS in
  the EU both stores and handles it there. If handling has to stay in the EU too, that
  decides §6.2 for the VPS.
- **Deleted isn't gone at once.** D1 keeps a history that it can be put back to: 7
  days on the free plan and 30 on the paid one, always on. §7's times are for the live
  database, and the privacy policy has to add this. A VPS's backups raise the same question.
- **Apple and Google are worldwide** and handle every alert wherever the relay is. No
  choice of host changes that.
- **More than one place** is only for a hosted service that promises a region (§10).

## 7. Who sees what

| | Sees |
|---|---|
| The relay | The phone's Apple or Google token, that an alert was sent to it, when and its padded size. The network address of the server and phone while they are connected |
| The relay keeps | For each send address: a hash of it and of its manage secret, the token (encrypted), when it was made and last checked, and a count of alerts for each day, for 30 days. Network addresses only as counters for §6.1, for a day |
| The relay's host | The same network addresses, under its own terms |
| Apple and Google | That Run·dere sent this phone an alert, and when. Not the text |
| Nobody but your server and phone | What it says |

The relay's own request log is off, and an error it logs has no address or token in it.

**It can still connect some dots:** alerts to several phones coming from one network address
suggest that those people share a server, and their times show when a trip is being changed.
One phone's send addresses can be matched too, as they share a token.
This can't be hidden from a relay, so the admin's page and the privacy policy say it.

**The privacy policy** (rundere.app) says today that there is no central Run·dere service
that stores your information, and that the apps talk only to servers you add. Both stop
being true for someone who turns this on. Before release it needs:

- those two sentences corrected, and a "Phone alerts" section with the table above;
- how long things are kept, and how to have a phone removed;
- Apple's and Google's part in it, and the relay's host by name and where it stores things;
- the App Store's privacy answers and Google Play's data safety form updated to match.

A device token and a network address are personal data in many countries, and the project
would be the one handling them. That deserves proper legal advice before strangers' servers
use it.

## 8. The apps

| | iPhone | Android |
|---|---|---|
| New | The push capability, and a small extension that unlocks the text before it is shown | Firebase's messaging library, with its analytics and automatic start off |
| Permission | Asked when alerts are turned on | The same, on Android 13 and later |
| Won't work | If the person says no | The same, and on phones without Google's services |
| The key is kept in | The Keychain, on this phone only, shared with the extension | App storage, encrypted by the Android Keystore |

- Both get the Updates list, the switches and one app update. Older builds keep working
  and get no alerts.
- The Apple Watch shows the iPhone's alerts without extra work.

## 9. Later: flights

Not agreed in detail. It is here because the relay should suit it.

- The Run·dere server checks a flight more often as departure gets near and sends
  "Gate changed to B12" at once, without grouping. It is pointless after departure.
- **Each server uses its own flight data key** (proposed), kept as D-151 says. The relay
  never sees flight data, and the project doesn't pay for lookups or resell them.
- The provider can be swapped. Which one, what it costs and whether its licence lets the
  other travellers see the result are decided in that release, after a comparison with
  TripIt on real flights.

## 10. Later: a hosted Run·dere

SPEC-15 plans servers that strangers can join. This only keeps that possible.

- **A hosted server is one more sender.** Each region is a complete server (D-277), and each
  sends to its people's phones in the same way. The relay learns nothing about plans or
  accounts, and the apps need no change.
- **It needs a credential only for higher limits.** The limits on each phone suit any server,
  but one with many people would reach §6.1's limit for one network address. A sender
  credential, given by hand and never needed by a self-hoster, lifts that one. It doesn't
  replace send addresses. A copy of the relay used by the hosted service alone would need
  none.
- **The relay's address is on the project's own domain,** such as `push.rundere.app`, so it
  can change host without an app update.
- **It may need its own copy of the relay,** so that neither one's outage or flood reaches
  the other, or because a region promises where data is kept: tokens and network addresses
  pass through the relay. The apps therefore accept `push.rundere.app` and
  `push-<name>.rundere.app` from the first version. Without that, a second copy would need
  an app update. Each copy has its own Apple key and Google account.
- **Flight data needs a plan that allows business use.** The personal one a self-hoster may
  use doesn't cover it.

## 11. Settings

| Setting | Default | |
|---|---|---|
| Settings › Notifications › Phone alerts | off | §5. Needs `TX_SECRETS_KEY` or `TX_SECRETS_KEYS`, and sign-in |
| `TX_PHONE_ALERTS` | `true` | `false` removes the switch, for a server that must never contact the relay |
| `TX_PUSH_RELAY_URL` | the project's relay | §6.5 |

## 12. Tests the build must have

1. Another user never gets, lists or marks an update for a trip they can't see, and loses
   those they had when they lose access. The same for phones.
2. A decline tells nobody. Asking a real account and a made-up one gives the same answer in
   the same time.
3. Nobody is told of their own change, by any way in: web, API, MCP, review, a linked trip.
4. With the switch off, the server makes no connection to the relay.
5. A send address reaches one phone, can't read or change its token, and stops working once
   ended. An invented token gets no send address. The relay's requests, storage and logs hold no readable text. A changed or swapped alert
   doesn't open.
6. Every way a sign-in can end removes its phone.
7. With the relay down, saving is as fast as before and the list is complete.
8. On real phones: locked, off for a while, two servers, signed out, permission refused.

## 13. Build order

1. The trial in §6.2, on a real iPhone, with the one-time code of §5. Thrown away afterwards.
2. The Updates list, on the server and the web (D-304). Useful by itself.
3. The list in both apps.
4. The relay, with its limits, blocking and outside check.
5. Phone alerts on the server and in both apps, tried on the maintainer's own server first.
6. The privacy policy and store forms, before any app with alerts is released.
7. The email summary.

2 and 3 don't need the relay, and can be released before it. Migrations: the next free
numbers.

**Only the maintainer can:** make the Apple key, the Firebase project and the hosting
account, and publish the privacy policy.
