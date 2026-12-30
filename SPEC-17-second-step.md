# SPEC-17 — A second step at sign-in (MFA)

Status: **agreed in outline with the owner 2026-12-23; built for 5.3.** What the build
settled is marked *(build)*.
Release: **5.3**, before managed accounts (SPEC-16 §4.1).

## 1. Why

Run·dere knows where people will be and when their homes are empty. A password alone is
too little to protect that on a public address. An identity provider can ask for a second
step, but Run·dere's own passwords have none, so wherever they work they are the weaker way
in. An admin must be able to close that without an identity provider.

## 2. Decision

- **D-287 — An admin can require a second step from everyone, and nothing goes around it.**
  When it is required, no sign-in completes on a password alone: not on the web, in the
  apps, through a connected assistant, or after a password reset. The second step is a code
  from an authenticator app, with recovery codes for a lost phone. A sign-in through an
  identity provider counts only when a second step there is known (§5). Anyone can turn it
  on for themselves where it isn't required. Amends D-111 and D-194.

**Not offered:** codes by email or text message. A password reset already goes to the
mailbox, so an emailed code would make one mailbox enough to get in. **Later:** passkeys.
They resist phishing, but belong to one address, and a home server often has two.

## 3. Requiring it

- **Users › Sign-in security › "Require a second step"**, for admins. Or
  `TX_MFA_REQUIRED=true`, which the page shows and can't turn off.
- **An upgraded server** starts with it off, so nobody is locked out by an update. Admins
  see a notice until they turn it on or dismiss it. **A new server's** setup page has it
  ticked.
- The admin must have their own second step working before turning it on for others, and it
  must be proven (§3.1).
- *(build)* **Before it is turned on** the page lists every other admin, however long they
  have been one, and the accounts made in the last 30 days, and says to check them: someone with an admin's password could have made
  one. If that list changes while the page is open, it asks again. All other admins are
  mailed when an account is made an admin or created as one, with who did it.
- **Turning it on** ends every session, app sign-in and connected-app grant that was made
  without a second step. The page says how many people that is.
- **Personal API tokens** act without a person there, so they can't ask for a code. The page
  counts those made without a second step and says whose they are. They are revoked too, unless
  the admin ticks to keep them. Making one always needs a session that passed the second step.
  *(build)* The ones kept are marked at that moment, so a token made later never is, and
  can be revoked from the same page. A person who sets up their own second step ends their
  own older tokens with their other sessions, except those kept here.
- *(build)* **What was ended stays ended**, even if the requirement is lifted later.
- *(build)* **`TX_MFA_REQUIRED`** does the same at the first start with it on, API tokens
  included, and is logged. The server refuses to start with it on and no encryption key.
- *(build)* On a **new server** the requirement starts once the first admin's own second
  step works, so stopping halfway locks nobody out.
- **No exception by address or network.** The host name and a forwarded address come from
  the request, so a rule based on them could be talked around.
- **Turning it off** needs a fresh confirmation with a code. Each change is logged, and
  every admin is told.
- *(build)* Behind a trusted proxy header, confirming is only typing the username, so turning
  it off there takes a code from the admin's own second step.
- It needs the server's encryption key (D-151), as the codes' secret is stored encrypted.
  Without a key the page says what to set.
- *(build)* **Until someone has set theirs up, whoever can read their mailbox can do it for
  them**, with their password. The page says so, lists who hasn't yet with their
  addresses, and can email them a reminder, one a day at most and with no link in it.

### 3.1 What a password alone may have set up *(build)*

Until a second step is required, a password is enough to change an account's address or to
set up its first second step. Someone who has stolen one could prepare that way and still be
in afterwards. So:

- **Every change of address** is in the account's log, and the old address is told, without
  the new one. Setting up a second step is logged and mailed too. The account page lists
  these, which is how someone no email reaches finds out.
- **An address is doubted** for 90 days after its owner changes it from a session that hadn't
  passed a second step. **A second step is unproven** unless it was set up with a link emailed
  to an address that isn't doubted, with a link an admin handed over, while the account was
  being created, or from a session that had passed a proven one. A step never proves itself:
  a change made after passing an unproven one, or removing it, is as doubtful as before. An address the
  operator, the provider or the person signing up set isn't doubted. One an admin typed when
  creating an account is, unless that admin's session had passed a proven second step.
- **While a second step is required**, a doubted address is sent no setup link, a link sent
  there earlier stops working, and an unproven step opens nothing: no sign-in, and no
  session, app or token made with it, the tokens an admin kept included.
- **An admin's word settles it.** Users › Sign-in security lists these accounts before it is
  turned on and after. For each, the admin confirms "This is them", or clears the second step
  and hands over a link. The person is told. It needs a fresh confirmation (SPEC-13 §3.2).
- **It is their word only when their own second step is proven.** Otherwise a thief with an
  admin's password could set one up and vouch for themselves. "This is them", handing over a
  link and requiring a second step always need a session that passed a proven one. Clearing
  a second step, making someone an admin, creating one, and turning passwords back on need it once
  the admin has a second step, so a server where nobody uses one still works. Requiring it
  doesn't prove the admin's own. An admin whose own is unproven sets it up again with the
  link emailed to them, asks another admin, or uses `python -m app.cli mfa-confirm <username>`.
- **It covers what they were shown, and nothing since.** Each of these forms, and the one that
  emails a reset link, carries a keyed digest of the account as the page showed it: address,
  second step, password, sign-outs. The account is locked, compared and changed in one go.
  If it differs, nothing happens: "This account changed since you opened the page". The page shows the
  whole address, as a masked one can hide a change. An emailed link goes to the address it was made for.
- **The account's log** has one line for each kind of change and who made it, with a count, and
  the everyday ones (recovery codes, wrong codes) last. Repeating one can't push another off.
- **What this can't stop:** someone with the password of an admin who has no second step yet
  can make an existing account an admin. That is listed (§3), not blocked. An account they
  create waits for a proven admin's word. Whoever reads a
  person's mailbox and knows their password can set up a proven step (§3).
- **Nothing is known about addresses changed before 5.3.** The page says so.

### 3.2 What a password alone may have given away *(build)*

What was given away with only a password doesn't outlive the person's second step unasked.

- **Links to other servers** (SPEC-14) say whether the session that made them had passed a
  proven second step (`trip_links.made_with`). Links from before 5.3 count as not.
  - **When a person's first second step is proven,** their unused invitations made without one
    end. Their joined links made without one **pause** (SPEC-14 §5.4) until they say, on the
    page below, to keep or remove each. Nothing joined is deleted without them.
  - **While the server requires a second step** and the owner has none proven, links made
    without one pause as well, and such invitations can't be used. If the requirement is lifted
    before the owner sets one up, they go on.
  - Whoever has a proven second step, and everyone where one is required, can invite only from a
    session that passed it. An API token an admin kept can't.
  - For a trip without an owner, whoever made the link counts as its person, and once it waits any
    admin can answer.
- **The person is mailed** when an invitation to another server is made and when somebody
  joins, with the trip's name and nothing else of it. Not to an address in doubt, and at most
  20 a day.
- **Shares with accounts here go on,** so that turning this on doesn't cut families off. API
  tokens and connected apps do as §3 says: setting up a second step ends the older ones with
  the other sessions, except the tokens an admin kept.
- **"Who and what can reach your trips"** (Account, `/account/access`) lists all of it: who can
  see or edit their trips here, requests not answered yet, links and invitations to other servers,
  API tokens and connected apps. Each has its date (being on a trip's roster has none) and a Remove
  button. So have support access (with its end) and the connections to AirTrail and
  AdventureLog, with the address they send to. An admin also sees who can see the trips nobody
  owns. Who is in their household is named for information: that alone opens no trip.
  - A household's manager also sees its other managers and what they can do, the invitations
    waiting (everyone joins as a member), and for 30 days the logins approved and people added,
    with who did it.
  - It comes right after setting up the first second step, if there is anything on it, and Home
    has a line about it until **"This is all right"**. That lets paused links go on, and removes
    the tokens that are ticked; those made without a second step are ticked from the start.
  - Saying so takes a session that passed the person's proven second step. It covers what the page
    showed: if anything changed since, it asks to look again.
  - An assistant or app can't open it.
  - **Someone whose sign-in provider asks for the second step** has none to set up here. They are
    sent to the page once, at their first sign-in the provider vouches for, if there is anything on
    it. Behind a sign-in proxy that asks for one, Home has the line instead.
- **In a household** (SPEC-16) a password can make managers, bring people in and approve logins.
  The rules cut what that opens, instead of following who did what for whom:
  - **A login opens the trips of whoever approved it,** and no others (SPEC-16 §6). So a household
    somebody else runs never opens Ana's trips by itself.
  - **What waits:** a manager made, a person brought in and a login approved in a session without a
    proven step, once a step stands between that password and the account: the person proves one, or
    the server requires one. When it is proven, this is written down, and removing the step later
    changes nothing. Lifting the requirement ends the wait for managers and people. A login put off
    her trips by it stays off until she lets it in there.
  - **Only from the 30 days before the step came to stand.** Older things aren't paused, and are
    listed where the page lists them anyway. Mails went out when they happened, and somebody who
    left a household long ago mustn't get a say in it. A server without email has only the
    account's log and the page for that. Links to other servers have no such limit: only the
    person's own trips hang on them. So a manager somebody planted more than 30 days before still
    acts. They are listed on the page, and on a server without email no notice of it was ever sent.
  - **What was already taken isn't undone.** Whoever could manage a person before the step came to
    stand may have read what was entered for them, and may have kept a copy (SPEC-16 §6), or the
    person themself by taking them out of the household.
  - **Nobody gains by saying no.** An answer takes something away, and never gives the one who
    answers a power.
- **A household's managers** record who made them, when, and whether that session had
  passed a proven second step (`household_members.manager_by`, `manager_at`, `made_with`).
  - **One made without it waits** once the person who made them has a proven step, and while the
    server requires one. So does everyone that manager made without one, all the way down. They
    stay a member, and can do nothing a member can't. Their invitations
    can't be used meanwhile. Whoever started the household never waits.
  - **Who can confirm them:** a manager of the household who is sure: made or confirmed with a proven step,
    or who started it. And whoever made them, also after leaving, if that one is sure. It takes a session
    that passed a proven step, on this page or the household's. They can also say no, which makes the
    manager a member. It is the one case where a manager ends another's role (D-288), and it ends once they
    are confirmed.
  - *(build)* **One rule says who may answer** (`households.may_answer`), for managers, members let in, people
    brought in, logins and managed accounts: never one who waits, or whom nobody is sure of. For what such a
    manager did, whoever made them answers, and so on up to the first who is sure, or a planted manager could
    make another and vouch for them. A manager made longer than 30 days ago who doesn't wait answers for
    what they did themself (accounts, members they invited, people, logins), though nobody is sure of
    them, and not for a manager they made or for what another did. A login only its approver can answer for,
    as it is about their own trips. With nobody sure left it stays as it is, and the operator's command is
    the way out, or for a managed account an admin.
  - **Nobody makes or confirms another surer than they are themself.** So a planted manager can't
    make a sure one with a second step of their own. When a manager nobody was sure of steps down,
    leaves or is deleted, the ones they made count as made by whoever made that one *(build)*.
  - **An heir is as sure as the manager they follow,** when the last one's account is deleted
    (SPEC-16 §6). A manager who waits doesn't count as one who is left. They can always step down,
    and leave unless that leaves someone with nobody (below).
  - **If nobody is left who can manage it,** the household has no acting manager. Its people stay as
    they are, the household's page says so, and only whoever runs the server can name
    one, which also settles its people who wait (not its accounts: the one named answers for those): `python -m app.cli household-manager <username>`, with `--with <member>` for someone who is
    in no household. No page or admin can: a member may have been planted too. While somebody can
    still confirm one who waits, the page says that instead.
  - *(build)* **Nobody without a login is left with nobody.** Leaving or closing the household is
    refused while it would leave such a person with no account that could look after them, not even
    once a manager is confirmed. The refusal names the command. Deleting an account is never
    refused: the page before it names who would be left, an admin is told how many, and the command
    line's dry run and deletion print them. They are kept, with nobody, and
    `household-manager <username> --person <number>` gives one to an account; `--unclaimed` lists
    them. That is only for someone whose account is gone: one that is closed, or waits to be deleted,
    can be opened again and keeps them. Someone the deleted account had been passed while it waited is kept in the same way.
  - Managers from before 5.3 count as made with only a password, by whoever the account log names
    and when it says.
- **Accounts a household's manager made** (SPEC-16 §4.1, D-299) record the same three times: who made
  the account, whose sign-in link was used last, since whoever used it chose the password, and who
  released it. The record is the account's own (`account_marks`) and stays with it when it is released
  or goes anywhere else. `scope.mark_in_doubt` decides, and every credential asks it with the rest
  (`second_step.passes`). One that waits is closed until the one in whose name it was done answers on this
  page, wherever they are by then, or while it is managed any sure manager. "Not us" gives nobody a
  power: only an admin or the operator opens an account that isn't managed any more. Unused links of
  theirs end, and so do deletions they asked for. The page lists the accounts
  made in the last 30 days, and shows a managed person who looks after their account.
- *(build)* **Members let in** record whose invitation it was and how sure that session was
  (`household_members.invited_by`, `joined_with`; `household_invites.made_with`). One let in with
  only a password, or by a manager who was made with one, waits under the same conditions and the same 30
  days. They stay a member; what waits is only what the household shares by itself (D-300): they
  get no new trips, don't see the ones they had, and those they share open for nobody, until a manager says that they belong there, on
  this page or the household's. A manager who is sure can. **Remove** takes
  them out. The trips made meanwhile stay unshared. `scope.unsure_members` decides.
- *(build)* **Sharing new trips with the household** (D-300), when only a password had turned it on in those 30 days, is
  turned off when the person's first second step is proven. The page says so, and lists the setting
  whenever it is on. Trips shared until then stay shared, are listed like other shares, and have a Remove button.
- **People brought into a household and logins approved** record the same
  (`traveler_identities.brought_by`, `brought_at`, `brought_with`). `scope.in_doubt` decides,
  inside `scope.can_act_for`. Whose words the homes and details are (D-294) is asked after that, so
  what an unlinked account entered stays hidden from whoever may open the person.
  - **A person who waits** is open only to the manager who brought them, while they manage that
    household. The other managers see the name. *(build)* So it is on trips: their nationality and
    preferences are read only on trips of the account they were brought in with, and on any other
    they are among those not included (`who.closed`). *(build)* An account that left, or is a plain
    member by now, can answer but not open them (D-291).
  - *(build)* **An import** (SPEC-13 §7) that brings people into the household is as sure as the
    session that started it. That is kept with the import, and whoever carries it on can't make it
    surer.
  - **A login that waits** is off the trips of the account it was approved with. *(build)* Whoever
    approved a login sees on the household's page which owners it still waits for on trips of others,
    by username only if they know that account anyway.
  - **Both are asked about on this page,** also when the account is a plain member or has left.
    "This is all right" opens them. *(build)* "Not me" gives a person back to the account, when
    they are still its own. Otherwise they stay closed to everyone, and a login stays off the
    trips, which can still be let in on each trip. Both answers take a proven step.
  - A login that is unlinked, or replaced by another account's, takes the record with it.
  - When the household closes, a person who waits goes to the account that brought them. When that
    is gone, closing is refused as above.
- **Mails.** The account in whose name it was done is mailed when it joins or leaves a household,
  steps down, closes it, names a manager, brings a person in or takes one out, or approves a login.
  The managers are mailed about new managers and logins. No names, not to an address in doubt, at
  most 20 a day.
- **Trips joined on other servers** (SPEC-14 §6, `linked_trips`) are left as they are by a first
  second step. The credential reads the host's trip into this account, is never shown, and opens
  nothing here. The host got the person's name as a traveller when the trip was joined, and ending
  it later doesn't take that back. What somebody with the password joined is among the person's
  trips, where **Leave** ends it. What they left takes a new invitation.
- **A connection taken away** ends a batch that is running: each write checks first.
- **Not on the page,** because it can only add, or lets nobody read anything of theirs: capture
  keys and the forwarding address (they add to the Inbox), trips others own that they are on, trips
  joined on other servers (below), and
  their yes to having their preferences count, combined, on one. Server-wide settings are the
  admins': SPEC-17 §3.1 is about those accounts.

## 4. Setting it up and using it

- **Setting up:** scan a QR code or type the key, enter one code, then save ten recovery
  codes, shown once. The QR code is drawn by the server; no outside service sees it.
- **When it becomes required**, a person sets it up at their next sign-in, before anything
  else opens. Whoever knows only the password mustn't get there first, so this also takes a
  one-time link sent to the account's email. If the server can't send email, or the account
  has no address, an admin hands the person the link; the link doesn't replace the
  password. A new account sets it up as part of being created.
- *(build)* **The link** works once, for an hour by email and 24 hours handed over. Its
  secret follows a `#`, which browsers don't send, so it reaches no log. At most three are
  emailed in 15 minutes. The email says that someone has the password. Someone turning it
  on by choice opens an emailed link too, where email reaches them. An admin is only ever
  shown a link for someone no email reaches.
- *(build)* Setting up can mean installing an app, so its signed cookie lasts 30 minutes,
  not five. It opens nothing but these pages. Whoever is half signed in can only set up a
  first second step, never replace one.
- **Signing in:** the password, then a page for the code. Between the two there is no
  session, only a five-minute signed cookie good for nothing else.
- **A code works once.** Wrong codes are limited. The answer never says which of the two was
  wrong to someone who hasn't passed the password.
  *(build)* **They are counted apart from wrong passwords**, so a stranger can't use up
  someone's tries: reaching a code takes the password. After ten wrong ones the wait is 15
  minutes, then 1 hour, 6 hours and 24 hours, until a right one. The person is emailed, at
  most once a day, and each time is logged.
  *(build)* **The person isn't locked out by a guesser.** Tries are counted for each address,
  not only for the account. A browser that gave a right code from the app is remembered by a
  signed cookie that opens nothing, and has its own count. A recovery code doesn't make one.
  The cookie belongs to the second step it was given for and to the password: setting the step up
  again, a new password or signing out everywhere ends it. The one browser in which the person
  themselves sets the new password keeps it, or following our advice to change it would leave
  them behind the guesser's ceiling.
  *(build)* **Ceilings for the account.** As an address can be changed at will, all browsers we
  don't know share a ceiling of twenty, with the same waits, and all remembered ones share
  another. Neither uses up the other. A right code doesn't clear one, or the person signing in would
  clear the way for the guesser. A recovery code gets past everything: it can't be guessed.
  *(build)* **A month's allowance** bounds what waiting can't: 60 wrong codes from browsers we don't
  know and 40 from remembered ones in 30 days, kept in the database, so a restart or a second
  worker doesn't add any. When it is used up, the person and every admin are told, and codes
  from those browsers are refused until the 30 days end. A recovery code still works, an
  admin can clear the step, and changing the password with a code ends the pause. For someone
  who signs in only through a provider, setting up the app again under Account does.
  *(build)* **Resetting the password with an emailed link** gives new browsers their tries back,
  as whoever was guessing no longer has the password. Not if the address is in doubt (§3.1), and
  at most twice in any 30 days, or whoever reads the mailbox could guess for ever. The 30 days
  themselves run on, and remembered browsers get nothing back.
  *(build)* **What a guesser gets**, with the password, any number of addresses and even
  remembered cookies: at most **80 tries in an hour and 200 in any 30 days**. Whoever can also
  read the mailbox, and so reset the password: **120 in an hour and 320 in any 30 days**. Most of a
  month's can fall on one day, where one allowance ends and the next begins. A
  code is one of a million and three are good at a time, so a month of guessing gets in with a
  chance below **1 in 1,000**. (200 is the end of one allowance and the start of the next, 100
  each; two resets add 60 each.) The hour assumes the default `TX_LOGIN_RATE_LIMIT`, and the
  waits are in memory, for each server process. So the hourly figures hold while the process
  runs: a restart clears them. The 30-day limits are in the database, depend on neither, and are
  what counts.
- **Confirming it's you** (SPEC-13 §3.2), and changing the password, the email or the second
  step, ask for a code too.
- **A password reset** never removes the second step or signs anyone in.
- **The person is emailed** when it is set up, removed, or a recovery code is used.

### 4.1 Lost phone

- A **recovery code** signs in once. New ones take a fresh confirmation and a new code from the
  app, never a recovery code, and can be made three times a day *(build)*.
- An **admin** can clear someone's second step. It ends their sessions, is logged and is
  emailed to the person, who sets it up again with an emailed link. It gives the admin no
  way in: they still can't set or see that person's password (D-211).
- A **household manager** can do the same for an account they manage (D-286), never another.
  *(build)* After a fresh confirmation, and with their own proven step once they have one.
- The **last admin** uses the command line on the server:
  `python -m app.cli mfa-clear <username>`. `mfa-link <username>` prints a setup link.

### 4.2 A password someone else chose *(build)*

An admin who creates an account types its first password, and so could sign in as that person
(D-211).

- **The person chooses their own** at the next sign-in, after the code and before anything
  opens. The same after the operator's `set-password` and `create-user`. The apps' password
  sign-in is refused until then, with `mfa_required` so that today's apps open the browser, and
  `choose_password` *(build)* so that an app can say which of the two it is.
- **Until they have, no admin can** clear their second step, hand over a setup link, confirm
  them (§3.1), or turn an SSO account's password sign-in back on. Any of these could complete
  a way in for someone who knows the password. An account nobody has signed in to is the
  exception, as it holds nothing, though not behind a trusted proxy header, where sign-ins
  aren't recorded. The way on is an emailed reset link, or the command line.
- **Accounts from before 5.3** are treated so for the admin's actions only, and nobody is made
  to change a password. It ends with the person's next own password. The exceptions are
  passwords the records show the owner chose (a used reset link, or the admin who set the
  server up). Sign-ups were never recorded, so they are included.
- A **household manager** never types a password for a managed account (SPEC-16 §4.1), and
  household links sign nobody in, so neither adds a way round this.
- **What this can't stop:** an admin who signs in to a new account first and chooses its
  second password too. The person then can't sign in with the one they were given.

## 5. Identity providers

- **SSO accounts:** the provider asks for the second step. Run·dere accepts the sign-in when
  the provider's token says one was used (`amr`). Many don't say, so an admin can state
  "This provider requires a second step" (`TX_OIDC_MFA_TRUSTED=true`). Otherwise Run·dere
  asks for its own as well. It never assumes.
  *(build)* The values are those of RFC 8176 §2. `mfa` counts, and so does `pwd` together
  with `otp`, `hwk` or `sc`. Nothing else does: not one method alone, not `sms` or `mca`,
  not a value the RFC doesn't list, and not `amr` as text instead of a list.
- **A trusted proxy header:** the same, with `TX_AUTH_PROXY_MFA_TRUSTED`.
- **An address that requires SSO** refuses the apps' password sign-in too, from 5.3.
  `TX_OIDC_FORCE_API_LOGIN` becomes **on** by default; it was off only until the apps could
  sign in through the browser (D-194), which both now do. Apps already signed in stay so.
- **An account that has moved to SSO** can no longer sign in with the Run·dere password it
  had before. An admin can turn passwords back on for that account, in case the provider is
  lost. This applies whether or not a second step is required, and the upgrade never
  removes the only way in: an account keeps its password until its next SSO sign-in.
  *(build)* A password an admin turned back on stays on through later SSO sign-ins. The
  operator can do it with `python -m app.cli set-password`. A reset link sent before the
  account moved stops working.
- *(build)* **The first SSO sign-in to an account that was already here** matched only its
  username. What the provider says about a second step tells nothing about whose the account
  is, so `amr` and `TX_OIDC_MFA_TRUSTED` don't count there: it takes the account's own code,
  or the emailed link and setting one up where one is required. Until then nothing about the
  account changes: no link to the provider, and its password still works.
- *(build)* **An address has one spelling.** Rules that go by it ignore case, port and
  trailing dots.
- *(build)* **Confirming it's you with SSO** (SPEC-13 §3.2) counts when the provider's token
  shows a second step, or takes the person's own code after the round trip.

## 6. Every way in

| Way in | When a second step is required |
|---|---|
| Web password | Password, then code |
| `/api/v1/auth/login` | Refused with `mfa_required`: use the browser sign-in. `/api/v1/auth/methods` says `password: false` |
| App or connected assistant (`/oauth/authorize`) | Through the web sign-in, so the same. Refused with any `Authorization` header |
| App refresh token, connected-app grant | Works only if it began with a second step |
| Setup, registration, a household or managed account's link | Sets it up before anything opens |
| Password reset | Changes the password, then signs in as usual |
| SSO, proxy header | §5 |
| Personal API token | Made only from a session that passed. Older ones revoked, §3 |
| Capture key and signed capture | Not a sign-in: adds to an inbox and reads nothing back. The build proves this |
| Linked trips (SPEC-14) | Not a sign-in: the invitation's code and the credential it is traded for open one trip's copy, on `/link/v1/` only. Inviting someone, and accepting an invitation, need a session that passed. An invitation opened while signed out waits in that browser tab, through the second step and its first set-up, and nothing else after a `#` does. A setup link opened from an email in another tab finds none there: the first tab still has it |
| Demo server | Off: it holds nothing real and changes nothing (D-198) |

`/api/v1/auth/methods` adds `mfa_required`, so apps can say why. An account with its own
second step on follows the same table when the server doesn't require one.

## 7. Data

`user_mfa`: `user_id` (unique), `secret_enc`, `confirmed_at`, `last_step` (so a code works
once), and *(build)* `pending_enc` (a key being set up; the old one works until it is proven)
and `link_hash`, `link_expires_at` (the setup link). *(build)* `users.password_kept` and
`personal_api_tokens.mfa_waived` record an admin's choices in §5 and §3. *(build)*
`user_mfa.enrolment_id` names one setting-up of the step, and `wrong`, `wrong_since`,
`known_wrong` and `known_since` count the month's wrong codes (§4); `given_back_at` and
`given_back_before` are the last two resets that gave tries back. `reviewed_at` is when the person
said §3.2's page was all right. `trip_links.made_with`; `household_members.manager_by`,
`manager_at` and `made_with`; `traveler_identities.brought_by`, `brought_at` and `brought_with`;
and `users.access_review` (for someone whose provider vouches: `waiting`, then `done`) are §3.2's too. *(build)*
`users.email_unproven_at`, `user_mfa.proven` and `user_mfa.link_proven` are §3.1's, and
`users.password_chosen_by` is §4.2's. `mfa_recovery_codes`: `user_id`, `code_hash`, `used_at`. Web sessions, refresh
tokens, grants and personal tokens record whether a second step was passed. Never exported
(SPEC-13 §2), never logged, removed with the account. One small new dependency draws the
QR code.

## 8. Tests the build must have

- One test walks every route that issues a session or a token, and fails when a new one
  isn't in §6's table.
- With it required: a correct password alone opens nothing, on any row of §6. A session
  made before it was required no longer works.
- A code can't be used twice, even in two requests at once. Neither can a recovery code.
- Someone with only the password can't set up the second step. The five-minute cookie opens
  no page, API or MCP call.
- An admin who clears someone's second step can't then sign in as them, by any chain of
  admin actions, with email working and without.
- Someone with only a password who changes the address, or sets up a second step, before one
  is required isn't in afterwards.
- Someone guessing codes from any number of addresses can't lock the person out, and gets no
  more tries than §4 says.
- An admin's click acts on nothing that changed since the page was opened, at whatever moment.
- An admin's stolen password vouches for nobody.
- A link to another server that only a password made opens nothing once the person has a second
  step or one is required, until they say it stays. Nobody with only the password can say so.
- An account a manager made with only a password, or let somebody into with a link, opens nothing once
  a second step stands in between, by any credential, until a sure manager says so.
- A household manager that only a password made has no manager's power on any page, API or profile
  once the person has a second step or one is required, and can't be confirmed by another such one.
- Whatever household somebody with only a password brings a person into, its other managers can't open
  them once a step stands in between, and a login approved there opens none of the owner's trips.
- Nothing entered for a person who waits is read by anybody else, on a trip, in an export or on a
  profile page. One test walks every reader.
- Leaving or closing a household leaves nobody without a login with nobody.
- Somebody who left a household more than 30 days before can't pause its manager or answer about
  them. Saying no makes nobody a manager. An heir is no surer than the one before.
- An SSO sign-in with no `amr`, and no statement from the admin, is asked for a code.
- On an address that requires SSO, the apps' password sign-in is refused. An account that
  has moved to SSO can't use its old password on any address.
- Upgrading from 5.2.1 with it off changes nobody's sign-in, except as §5 says.
