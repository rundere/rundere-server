# SPEC-16 — Households

Status: **agreed 2026-12-22; managed accounts (D-286) and what they change about sharing
settled with the owner 2026-12-23.** Built so far: households, their managers and members,
invitations, people without a login (§3, §6), sharing new trips and the order of the
pickers (§4), managed accounts (§4.1), and their API (§9). Release: **5.3**, with
linked trips and import (SPEC-14, SPEC-13 §7).

## 1. Why

Families already plan together by being on the same trips. Two things are missing:

- **Setting up someone who has no login needs a server admin.** A child's or a
  grandparent's homes, preferences and packing can be edited only through
  `app/acting.py`, which is for admins. On a home server the parent usually is the
  admin. On a server run by someone else, nobody in the family can do it.
- **Nothing groups accounts.** Each trip is shared with each person by hand.

## 2. Decision

- **D-280 — A household groups people. It never owns data.** One or more adults manage
  it. Accounts can join it, and people without a login can belong to it. Trips, journals,
  files and costs stay with the person who owns them, so leaving never means splitting
  anything up. A household by itself opens nothing: being on a trip, or a share, still
  decides who sees it (D-122, D-199). Amends D-250 (who approves a child's link) and
  extends D-211's acting-for rule to managers.

- **D-286 — A household can have managed accounts.** A manager can create an account for
  someone in the household, such as a child. The household's managers can send it a new
  sign-in link, turn it off and on, and delete it, and can view the trips it owns. They
  can do none of that to an account that joined by invitation, whoever its owner is.
  Being a manager gives no server admin rights, and being an admin gives no household
  rights. Amends D-122, D-199 and D-211: a manager is one more way to view a trip. §4.1
  has the rules.

- **D-288 — Household members are picked, never matched, and no manager outranks another.**
  A name on a booking or typed as a guest never puts a member on a trip; ticking them does
  (§4). A manager can't remove or demote another manager, but any manager can close the
  household. An account leaves one household before it joins another. A manager never learns
  whether the person they invite has an account (§6). In review, only the capture's owner sees
  their household, and only a member's shown name is compared. Each manager who invites someone
  has a row of their own, so a "no" outlasts any one of them. When a manager's account is deleted
  and no other manager can act, the longest-standing member who can takes over.

- **D-291 — A household's person without a login is its managers' alone, and their first
  login opens only the trips of whoever approved it.** Settled while building.
  - An admin who could act for a traveller can't once that traveller is in a household,
    unless they manage it (§4). Copies are for managers, picked by name (§6).
  - A name alone never reaches a household. Someone who signs up says which manager plans
    their trips, by username, and only that household's managers are asked. Whether the
    name or the username was right is told to nobody (§6).
  - When a manager approves a child's own login, it opens that manager's own trips. All others,
    also of the household's other accounts, wait for their owner (§6), and go on waiting when the child is taken off and added again.
    Approving doesn't add the account to the household.
  - What the managers entered stays the child's after their first login. On a trip it counts
    once the child is let in and says yes themself (D-289).
  - Saving for someone the reader may not act for is a 404. It never saves to the reader's
    own profile instead.
  - After an account is deleted, a guest passed to another trip owner arrives as a name only.
    Someone who belongs to another account is never deleted with the leaver's trips.

- **D-299 — What a manager may do to an account they made, and how that is kept from
  growing.** Settled while building D-286; the rules are in §4.1.
  - Only creating an account marks it managed. A provider's or proxy's user never lands in
    one because the username matches.
  - What a password alone did here waits for the manager's second step, as in SPEC-17 §3.2. It is
    written on the account, not on its place in the household, so nothing washes it out: not release,
    closing, leaving, joining another, a new password, nor the manager's own account being deleted.
  - Saying "not me" closes an account and gives nobody power over it. A parent can't take back a
    released teenager's account this way.
  - Whatever lets somebody in, or can't be undone, takes a fresh confirmation, so it is on the
    web only.
  - A manager's view is for looking: such a trip can't be exported, nor have a journal entry of
    the manager's attached.
  - Ten accounts are made in 30 days at most, whatever became of them.

- **D-300 — Sharing new trips is a choice about one household, made by one person, about
  what comes after it.** Settled while building.
  - **It belongs to the membership,** not the account: leaving, being removed or closing
    ends it, and the next household is another choice. It is off for everyone who joins. An
    account that is turned off, or starts its 7 days to deletion, loses it at once; opened
    again, it shares nothing until the person says so again.
  - **The shares are written once,** right after the trip is made, and nothing writes them
    later. So turning them off for a trip lasts, there is no "on again" for one trip (the
    owner shares it by hand), and nobody gets anything older: not by joining, by being
    confirmed, or when the setting is turned on. If writing them fails, the trip is there and
    isn't shared.
  - **Which trips:** made on the web, in an app or by an assistant, or by a booking of theirs.
    **Not** a trip that was already over when it was made (its last day, or its first when it
    has no last, was before yesterday): old bookings put in later are the past, and sharing is
    about new trips. Nor one made by a booking that came in an account's archive.
    An import, a trip file, a linked copy, a hand-over and a trip nobody owns share nothing.
  - **Turning it off** is about new trips. The trips shared so far stay shared until the owner
    takes back one, on its page, or all of them at once, on the Household page.
  - **By hand wins.** Sharing such a trip with a member by hand ("Always keep"), or their yes to a
    request, makes it an ordinary share, which outlasts the household. One made by hand before is
    left as it is.
  - **It introduces nobody.** Somebody who sees a trip only this way isn't "someone you know" to
    the others on it, nor they to them, and no name on a booking is matched because of it
    (D-265, D-270, D-288).
  - **Nobody inherits a trip by it.** When the owner's account is deleted, a trip only the
    household saw is deleted too, and one handed to somebody else keeps none of these shares.
  - **Who is told.** That somebody sees a trip through a household is shown to its owner and
    to that household only; to anyone else on the trip they are a viewer like the others (§5).
    Nobody is told who has the setting on. Whoever has it on is mailed when somebody joins, because one more
    person will see their new trips. Those mails go after the answer, or its time would tell how many
    share. Whoever sees such a trip can tell that its owner shares, and the page says so.
  - **It is never the viewer's own next trip.** A trip somebody sees only this way is in their
    Trips list, last and under "Shared by your household" (`via_household` in the API). It is
    not on Home, and never their next trip, countdown, next moment or matched theme (D-259). One shared
    by hand, or joined on another server, is as before.
  - **What a viewer sees** is said before the choice, and before a yes to an invitation: the
    timeline with notes and booking references, as for any share, and no costs, packing or journal.
  - **Not to somebody whose place isn't sure** (SPEC-17 §3.2): let in with only a password, or by a manager made
    with one. Shares they had wait too, and open again when a manager says they belong
    there. It goes both ways: until then the trips they share open for nobody. The owner and the
    household see on the Sharing tab who waits; anyone else on the trip doesn't see them listed. A login the owner hasn't agreed to (§6) isn't let in this way either.
  - **The person's own hand:** the setting, and everything about membership, takes the web or
    Run·dere's own app. No API token, connected app or MCP tool.

This replaces the idea of a workspace that owns its members' data, which would have
rewritten ownership on every personal table.

## 3. Who is in one

| | Who | Can |
|---|---|---|
| **Manager** (head of household) | An account. At least one | Invite and remove members. Create and look after managed accounts (§4.1). Add people without a login and set up their homes, preferences and packing. Name another member a manager. Rename or close the household |
| **Member** | An account | See who is in it. Choose whether to share new trips with it. Leave |
| **Managed member** | An account a manager created | Use Run·dere like anyone else. See that the account is managed, by whom, and what that allows. Not leave alone, manage, or be a server admin |
| **Person without a login** | A traveller, not an account | Nothing: they don't sign in |

An account is in at most one household. A household is on one server. A relative on
another server uses a linked trip (SPEC-14).

## 4. What it does

- **Pickers** put household members first when choosing travellers and shares, and for its
  managers its people without a login. They count
  as people you know (D-265, D-285).
  - **What that shows:** a member's name and username, both ways. Not who they travel with,
    or the travellers they made. An invitation makes nobody known. An account that is closed
    or waiting to be deleted drops out.
  - **What adding them to a trip then shows.** Nothing of their preferences until they say
    yes on that trip (D-289, SPEC-3.2). Until then it says they aren't included, whether they
    said no, haven't answered or have none saved. The invitation and the Household page say
    that they are asked. No manager can answer for a member.
  - **A member is only ever picked, never matched.** Someone on a trip can edit it (D-199),
    so a name alone must not put a member on one: not a passenger's name on a booking
    (which adds people you already travel with, D-270), and not a guest typed by name. In
    review a member is listed under Who flew, unticked, with a note when the booking names them,
    and joins the trip when ticked. Once
    you are on a trip together, D-270 applies as for anyone. Only the member's shown name is
    compared, never their other names, and only the capture's owner sees members there: an
    admin with support access doesn't (D-211).
- **Acting for someone.** A manager can open the home, travel, packing and discovery
  profiles of a person without a login, the pages an admin uses today (`?for=`). An
  admin of the server gets no new access.
  - **One rule, `scope.can_act_for`**, for the web and the API. Someone in a household is
    its managers' alone: an admin who could act for a traveller can't once that traveller is
    brought into one, unless they manage it. Anyone else without an account stays as before.
  - **It is asked again when the change is made**, with the household and the person held, so
    a page opened earlier saves nothing after its reader stepped down or the person got a
    login. The answer is a 404. It is never saved to the reader's own profile instead.
  - **Members see their names only**, on the Household page. For a manager they are also in
    the pickers, to pick and never to match (D-288), except the ones that manager added
    themself, who are matched like any traveller they made (D-265).
- **"Share my new trips with my household"**: each account's own setting, off by default.
  When on, a trip they create or that a booking of theirs creates is shared view-only
  with the household's accounts. The trip page shows it and can turn it off for that trip.
  Existing trips aren't shared, and someone who joins later sees those made after. D-300 has
  the details.
- Accounts that travel are still added as travellers. View-only sharing doesn't make
  anyone a traveller.

### 4.1 Managed accounts (D-286)

- **Creating one** takes a username, the person's name and, if they have one, an email. It
  can be for a person without a login who is already in the household: their traveller
  becomes the account's. The manager gets a one-time link where the person chooses a
  password. No manager ever sees or types a password.
  - *(build)* **For a person already here** it is as when a manager approves a login (§6): what was
    entered is theirs, it counts on a trip once they say yes (D-289), they are on the trips of the
    manager who made the account, and every other trip waits for its owner.
  - *(build)* **A taken username is told** (D-250), also when only its capitals differ, and nothing
    else about other accounts. An email the manager types isn't the account's: nothing is sent to it, no
    password reset either, until the person takes it when they open the link. Tries are limited like sign-ins. A username is one word, without `@`, so that it can't pass
    for somebody's address.
  - *(build)* **Without an email** the account isn't asked for one at every visit (amends D-220):
    its managers can make a new link. It is asked once it is released.
- **The server decides.** Where Run·dere signs people in, an admin turns "Household managers
  can create accounts" on or off. It is **off** by default, because otherwise anyone with an account
  could make more on a server whose sign-up is closed. A household can have 10. A manager
  who is also an admin can always create one, and so can use this on day one.
  *(build)* A household, or one manager, also makes no more than 10 in 30 days, counting those
  released or deleted since. The switch is on the Users page, is logged, and every admin is told.
- **Passwords only where Run·dere handles them** (owner, 2026-12-23). Where an identity
  provider decides who signs in, a manager can neither use that authority nor go around it.
  Each account is marked local, OIDC or proxy, and one server can have all three, so the
  rule goes by the account and by the address the manager is on:
  - **A sign-in link** is only for a local account. The password of an OIDC or proxy
    account belongs to the provider.
  - **On an address that requires SSO** (`TX_OIDC_FORCE_HOSTS`), a manager can neither make a
    sign-in link nor create an account, as registration and resets are refused there now.
    On an address of the same server that allows passwords, they can.
  - **On a server that trusts a proxy's sign-in header**, no manager can create an account.
    *(build)* Nor make a link, for any account.
  - *(build)* **It is asked again when a link is used,** so one made elsewhere, or before the account
    moved to SSO, doesn't work there. An account a provider has vouched for gets no link either
    when an admin turned its password back on (SPEC-17 §5).
  - *(build)* **A manager chose the username, so a match proves nothing.** Someone who signs in with SSO
    or through a proxy under the username of an account a manager made isn't taken into it, released or
    not. The page says that the username is in use here and what to do, and not whose it is. Its person
    connects it to SSO from their Account page, signed in; or an admin, asked by them, allows it on the
    Users page. The first SSO sign-in ends every session there was.
  - All of this holds for a manager who is an admin too, and the page says why.
  - Turning an account off and on, ending its sessions, deleting and releasing it work for
    every kind, because Run·dere keeps its own sessions. If a managed account moves to SSO
    it stays managed, without sign-in links.
- **A second step** (SPEC-17, D-287), where the server requires one, applies to managed
  accounts like any other. A manager can clear a lost one for an account they manage.
  *(build)* A sign-in link replaces the password only: an account with a second step still asks for
  its code, and one that needs a second step sets it up right after.
- **What a manager can do to it:** make a new sign-in link, which ends its sessions; turn
  it off and on; delete it, through D-242's confirmation and 7 days; release it.
  - *(build)* **The sign-in link** is `https://<server>/household/sign-in#<code>`: 256 random bits after
    the `#`, shown once, stored as a hash, for 24 hours and one use. It says who it is for before it
    is used. A newer one ends it; so does turning the account off, or its maker no longer being a
    manager. Making or using one ends reset links already sent. The old
    password works until the link is used. A manager makes 10 a day at most, and 3 for one account.
  - *(build)* **Whoever uses it says which email** resets go to: another, the one the manager typed
    (shown masked), or none. An address the person gave and signed in with isn't shown, and can be kept;
    one changed with only the password can't. One that another account here uses is left off. The page
    says so before, for everyone, and leads to Account afterwards, where they see which is saved.
    A link gives one try, and an address 3 a day, so nobody learns who is here.
  - *(build)* **Mails about one account** are 5 a day at most, whatever is clicked, besides those about a
    link and a deletion, which have limits of their own (3 and 2 a day) that nothing else uses up. The
    account's log has everything.
  - *(build)* **Turning on** is for an account a manager turned off. Its choice to share new trips with
    the household ended when it was turned off, and is its own to make again (D-300). One an admin turned off is the
    admins' to turn on.
  - *(build)* **A deletion a manager asked for** can be cancelled by any manager and by an admin, and by
    the person once the account is released. One the person or an admin asked for isn't a manager's
    to cancel. Shared trips pass on as when an admin deletes an account (SPEC-13 §3.6).
  - *(build)* **A fresh confirmation** (SPEC-13 §3.2) is asked for creating, a link, clearing a second
    step, deleting and releasing. Once the manager has a second step, the first three also take a
    session that passed it, and a step set up with only a password doesn't count (SPEC-17 §3.1).
- *(build)* **What only a password did waits** (SPEC-17 §3.2). When a second step comes to stand between a
  password and the household, the accounts it made, let somebody into with a link, or released (closing
  the household included) in the 30 days before are closed: nobody can sign in, and their sessions, apps
  and tokens stop. Links not used yet end, and so do deletions asked for.
  - **It is the account's** (`account_marks`), whoever manages it by then or if nobody does.
  - **The one in whose name it was done is asked** on `/account/access`, also when they have left or the
    account was released. Only somebody sure is ever asked: when nobody is sure of the manager who did
    it, it is whoever made that manager, or whoever made that one, up to the first who is sure (SPEC-17
    §3.2), also after those in between are gone. While it is managed, any manager who is sure can answer
    too. With nobody sure left, only **Open again** or the command below opens it.
  - **An account made by one that waits** waits with it: once released, an account can start a household
    and make others.
  - **"This is all right"** opens it, and covers the address given with that link, if it is still the one.
  - **"Not us"** leaves it closed, signs it out everywhere and removes its connections, API tokens and
    connected apps. While it is managed, a sure manager can then make its person a new link (if somebody
    had used one; making it without saying "Not us" first removes the same things), or delete it (if somebody had made it). Otherwise nobody in the household can do
    anything with it.
  - **An admin or the operator opens one** that nobody can answer for, or that somebody said no to: **Open
    again** on the Users page, with the admin's own proven step, or `python -m app.cli open-account
    <username>`. It takes away the password, second step, email, SSO and connections, releases the
    account, and gives a one-time link for its person. An admin could open that link, as a manager could
    a sign-in link: it is in the log and the old address is told. It works for no other account (D-211).
  - **What was removed** is named on the person's Home until they have read it.
  - An account that waits can't be released by a manager, and gets no trips the household shares by
    itself (D-300). An admin's release, or turning it off and on, doesn't end the wait. Nor does the
    operator naming a manager: that says nothing about who is in an account. No manager makes one surer
    than they are themself.
- **What a manager can see:** the trips it **owns**, view-only. That is what a viewer
  sees: no proposals (D-252) and no costs (D-183). Not trips it only travels on or was
  shown, which belong to other people, and not a linked copy (D-273). These trips are
  marked with the person's name and stay out of the manager's own lists, Home and Next up
  unless they ask for them, as support access does (D-267).
  *(build)* Only a manager who acts counts (SPEC-17 §3.2). The view ends while the account waits to be
  deleted, as support access does, and not when a manager turns it off. A trip that passes to the
  account is one it owns. The manager can't export such a trip, also not as a PDF, nor attach a
  journal entry of their own to it. It makes nobody on the trip a person they know (D-265). An
  assistant finds these trips only when it asks for them (`managed`). A list that holds them counts as
  a look.
- **Never, even here:** its inbox, documents, journal, packing or preferences. A sign-in
  link would let a manager in as that person, so the page that makes one says so, the
  account is signed out everywhere, and it is written to the person's own account log.
- **Nothing is hidden from the person.** Their account page says that the account is
  managed, by whom and what that allows. Each thing a manager does is in their account
  log. A trip's Sharing panel lists the managers who can see it, for everyone on it.
  *(build)* Each manager's first look of a day is logged too. The account and the other managers are
  mailed about what is done, without names, and never at an address nobody has signed in with. Somebody
  whose account a manager turned off is told so, once their password was right. Pages and emails that say
  who can help with signing in name a manager to a managed person, and an admin to others.
- **Releasing** makes it an ordinary member, for good. A manager or a server admin can do
  it. Giving it admin rights releases it. Closing the household releases them all. A
  managed account is released or deleted before it can leave the household or be removed.
  *(build)* Releasing signs the account out everywhere, so whoever came in with a manager's link signs in
  again. One a manager had turned off is on again. The Household page says why a managed member can't
  leave. The Users page tells an admin that
  an account is managed, and not by whom or in which household. Deleting its own account is the
  person's right, as anyone's.
- **An existing account can't be made managed.** It joins as a member, whoever invites it.

### 4.2 Everyone who can see a trip

One rule decides, in `app/scope.py`, for the web, the API and MCP. The first row that fits
is the person's role. The trip's Sharing panel names everyone in it.

| Why | Role | Ends when |
|---|---|---|
| The trip is a linked copy of yours (D-273) | As the host gave it, never owner | The host removes you, or you leave |
| You own it | Owner | You hand it over |
| You are on its roster (D-122) | Traveller: views and edits | You are taken off it |
| It is ownerless and you are an admin (D-211) | Admin | It gets an owner |
| It was shared with you, by hand or after a request (D-285) | Viewer | The owner removes the share |
| Its owner shares new trips with your household | Viewer: an ordinary share, marked | The owner removes it, or either of you leaves |
| Its owner's account is managed and you are a manager | Viewer | The account is released, or you stop being a manager |
| Its owner gave admins support access (D-211) | Viewer | They end it, or it runs out |

Someone on another server is never in this table on the host: they hold a link (D-272).
A household is never a way to edit a trip.

## 5. What it never does

This is about members whose accounts aren't managed. §4.1 covers the rest.

A manager can't see a member's inbox, documents, journal (D-134), packing, preferences or
costs they aren't part of (D-183). They can't open a member's trips that weren't shared,
reset a password, sign in as them, or delete their account. Household membership isn't
shown to anyone outside it.

## 6. Joining, leaving and growing up

- **Joining** takes an invitation from a manager and a yes from the person. By username
  or email on this server, or a one-time link for someone who has no account yet. It
  creates an account only where the server allows that.
  - **The manager never learns whether an account exists**, or that someone is in another
    household. As for a trip's share request (D-285): the same row and answer for any text,
    a "no" keeps showing as waiting and outlasts asking again, and nothing is emailed.
    The server does the same work either way, so the time taken doesn't tell.
    The person sees who asks and the household's name, not who is in it. All managers see
    what was typed. Members don't.
  - **7 days, and 20 at a time** per household, counting cancelled and answered ones. Closing
    a household and starting another resets neither the count nor a "no".
  - **An invitation ends** when its sender stops being a manager, or their account is closed.
  - **Each manager who asks has their own row**, and the list shows the text once. A "no"
    stays with every manager who asked, so none of them can ask again by starting another
    household. When a sender's account is deleted, their rows are cancelled and pass to
    another manager without the text, so the household can't ask again either.
  - **The link** is `https://<server>/household/join#<code>`: 256 random bits after the `#`,
    shown once and stored as a hash. Opening it uses nothing up. Someone signed in brings the
    code, sees who invites them, and answers. It works for whoever holds it until someone
    joins or says no.
  - **Someone already in a household** has to leave it before they can say yes.
  - **The invitation says what sharing would mean** before the yes: joining shares none of their
    trips; they can then choose to share their new ones with everyone in it, whoever joins later
    included; and they would see what others share this way from then on. It doesn't say whether anyone does.
- **Leaving, or being removed**, ends the household's automatic shares in both directions. So
  does an account being turned off or starting its 7 days to deletion.
  Trips they travel on, and shares made by hand, stay. Nothing of theirs is deleted.
- **The last manager** must name another manager or close the household before leaving.
  Closing it removes the group and its automatic shares only. If the last manager's
  account is deleted (D-242), the longest-standing member becomes manager, or the
  household closes if there is none. A managed account never becomes manager this way.
  - A manager whose account is closed or waiting to be deleted doesn't count as another
    manager: a member who can act takes over beside them. With no such member, they keep it.
  - **A manager can't remove another manager**, or take the role away. Each steps down or
    leaves themself, so neither parent can put the other out. Any manager can close the
    household.
  - *(build)* **The exception is a manager only somebody's password made** (SPEC-17 §3.2, D-287).
    Once a second step stands in between they wait, as a member, until whoever made them, or a
    manager who is sure, confirms them or says no. All checks ask `scope.acting_managers`.
    A manager who waits doesn't count as the last one, nor as one who is left. People such a
    session brought in, and logins it approved, wait in the same way.
  - If an admin closes the only manager's account, nobody can manage the household until the
    account is opened again or deleted. Members can still leave.
  - *(build)* Leaving and closing are refused while they would leave someone without a login with
    nobody to look after them (SPEC-17 §3.2).
- **People without a login stay with the household** when the manager who added them
  leaves, so the other parent keeps them. The one leaving is offered a copy of each. When
  a household closes, each goes to the manager who added them.
  - **Whose they are** (`owner_id`) passes to another manager when that manager leaves, is
    removed or is deleted. Stepping down changes nothing but who can open them.
  - **The copy** is a manager's to take, ticked by name and never by default, when leaving
    or closing. It holds the name, travel details, homes, packing and preferences. It is on
    no trip and in no household, and the two are changed separately from then on. What an
    account since unlinked entered as its own is not in it (D-294).
  - **Taking someone out** of the household gives them, with everything entered, to the
    manager who added them, or to the one doing it when that account is closed. The same
    goes for closing it.
  - **Deleting someone** deletes their homes, travel details, packing and preferences. A
    trip they are on keeps their name, as after an account's deletion (SPEC-13 §3.5).
  - **None of this changes a trip.** Nobody is added to or taken off one.
  - **Names are unique within the household** while they are in it, not per owner as
    elsewhere (D-265): refusing a name because another manager uses it for someone of their
    own would tell which names those are. When they leave and their owner has someone by that
    name, the one arriving becomes "Name (2)". A household can have 20 people without a login.
- **A child gets a login.** They sign up, type their name and the username of a manager who
  plans their trips, and a manager approves instead of an admin. From then on it is theirs
  and no manager can edit it. Being on a trip with an account means editing it (D-199), so
  approval alone opens only trips owned by the account that approved it, which is all that
  account can give. On any other trip, also of another account in the same household, they
  stay a name until that trip's owner confirms.
  - **A name alone never reaches a household.** The optional field is "Someone in a household
    plans my trips: their username", when signing up (open registration or a first SSO
    sign-in) and on Account later. The name is matched only among that manager's household.
    Without the field, a household's people are never matched and the name counts as free, so
    nobody learns that there is such a person. An account that already joined the household
    by invitation can claim someone in it without the field.
  - **Right or wrong looks the same.** The page, the next visit and the account's log are
    the same for a right name, a wrong one, a username nobody has, and one who manages no
    household. Any email goes out after the answer. A manager's "not them" isn't told
    either: it goes on waiting until they cancel. The limit is 10
    tries in 15 minutes per account and per address (`TX_LOGIN_RATE_LIMIT`).
  - **The managers are told, and no admin is.** A household's managers get one email per
    account, however often it asks and by whatever names. The request isn't on the Users
    page. No admin page or command lists, renames, deletes or links an account to someone in a
    household, and by id they are as missing as a wrong one. A request for anyone else goes to
    an admin, as before.
  - **A request is for one household** (`users.requested_household_id`). When the person is
    handed back or the household closes, nobody is asked any more; it never passes to an
    admin. A request an admin was asked doesn't pass to a household with someone brought in.
  - **Approving doesn't add the account to the household.** That takes an invitation and
    their own yes.
  - **What the managers entered stays**, and is the child's own from then on, as is the
    traveller (D-294). If an admin unlinks the login later, the managers get neither back:
    an admin looks after the traveller, and starts with empty pages. It stops counting on every trip until they say yes. On a trip that
    waits they can't answer yet: they are asked once let in.
  - **Waiting for a trip's owner** is `trip_travelers.awaiting_owner`. Until the owner
    agrees, the account is not on that trip for any rule, list, count or export, and
    everyone else on it still sees a guest, as in every list of people to put on that
    owner's trips. Only whoever decides who sees the trip is
    asked, and is shown the username. If someone who knows the person only as that name
    adds them to a trip of their own meanwhile, or a booking names them, that trip waits too. An ownerless trip waits for an admin.
  - **Taking them off doesn't answer for the owner.** Someone who waits on any trip of an
    owner, or did when taken off one or when it was deleted, waits on every trip of that
    owner's they are added to, until let in there. `roster_waits` keeps it, and trips that
    pass to a new owner take it along. The trips that have no owner count as one owner's.
- **Bringing someone in.** A manager can add a new person, or a traveller without a login
  that they own (D-265). Never someone else's traveller, and never one with an account.

## 7. Children

A person without a login is the simplest way to plan for a child: no account, no email.
A managed account is the next step, when they want to use Run·dere themselves (D-286).
Releasing it is the last.
Their data is a name, homes, nationality, preferences and packing, entered by a parent.
AI features that use preferences include it only as the trip's combined constraints, as
for anyone (D-251), and once the child has a login only after their own yes (D-289).
Whether a child may have an account, from what age and with whose consent differs by country. That is the operator's rule to set, and a hosted service
settles it per region before opening one.

## 8. Data

| Table | Columns |
|---|---|
| `households` | `id`, `name`, `created_at` |
| `household_members` | `user_id` (unique), `household_id`, `role`, `managed` (D-286), `manager_by`, `manager_at` and `made_with` (who made them a manager, when, and how sure that is: SPEC-17 §3.2), `invited_by` and `joined_with` (who let them in, and how sure that is), `shares_since` and `shares_with` (since when they share their new trips with it, empty for off, and how sure that is: D-300), `joined_at`, `turned_off`: a manager turned a managed account off |
| `account_marks` | One for each account a manager made, for as long as it lives (D-299). `user_id` (unique); `made_`, `entered_` and `released_`, each with `by`, `under` (who answers for a manager nobody was sure of), `with` and `at`: who made it, whose sign-in link was used last, who released it. `link_hash`, `link_by`, `link_with`, `link_at`, `link_expires_at`: the link that waits. `typed_email`, `sso_ok`; `removed`, for Home |
| `household_invites` | `household_id`, `created_by` (one row per manager who asked), `typed` (or `code_hash` for a link), `user_id` (the account it matched), `made_with`, `answer`, `cancelled_at`, `created_at`, `expires_at` |
| `traveler_identities` | adds `household_id`: a person without a login who belongs to one. NULL once an account is linked. `brought_by`, `brought_at` and `brought_with`: who brought them in or approved their login, when, and how sure that is (SPEC-17 §3.2) |
| `trip_travelers` | adds `awaiting_owner`: a child's new account waits for this trip's owner (§6) |
| `roster_waits` | `owner_id`, `traveler_id`: they waited on a trip of this owner's when taken off it (§6) |
| `users` | adds `requested_household_id`: the household this account asks to be linked in (§6) |
| `trip_members` | adds `via_household`: shares to remove when someone leaves (0080; going back removes them, or they would stay for good) |

- **Scope:** new predicates in `app/scope.py`: `household_of`, `is_household_manager`,
  `can_act_for`, `managed_owner_ids` (and `managers_of`, the same from the account's side). An
  automatic share is an ordinary share row. The one thing it adds is `open_shares`: it waits while its
  viewer's place isn't sure (`unsure_members`). A manager's view of a managed account's trips does
  change some: `trip_filter`, `can_view_trip` and `trip_role` gain §4.2's row.
- **Export (SPEC-13 §7.2):** a member's archive holds the household's name, their role and
  whether their account is managed. Not whether they share new trips. An import makes no account
  managed and never turns sharing on.
  A manager's also holds the people without a login, in full.
- **Limits (SPEC-15 §3):** a limit can be set on a household and shared by its accounts.
  Run·dere holds no prices or plans.

## 9. API and apps

`GET /me/household`, invitations, members, and people without a login under
`/api/v1/me/household/…`. Capability: `households`. The existing profile endpoints take
the same "for" person as the web. No MCP tools for membership. Older apps keep working:
nothing they use changes shape.

**Built:** `GET` and `POST /me/household/people`, `PATCH` and `DELETE …/people/{id}`,
`POST …/people/{id}/hand-back`, and `?for=<id>` on `/me/discovery-profile`, its `/editor` and
`/me/packing-profile`. A `for` the caller can't act for is a 404. Capability:
`household_people`. Answering a child's link request, and a trip owner's agreement to it, are
on the web only.

Managed accounts: `GET /me/household/accounts`, and `POST …/accounts/{id}/off`, `…/on` and
`…/sign-out`, for the apps and not for an API token or a connected assistant. Creating one, a
sign-in link, clearing a second step, deleting and releasing need a fresh confirmation, so they are
on the web. `GET /trips?managed=true` adds the trips those accounts own, `managed_account` on a trip
names whose it is, and `managers` on `/trips/{id}/shares` names who sees it so. In MCP only
`list_trips` changed, with the same `managed`. Capability: `household_accounts`.

With the capability `households`:

| Call | What |
|---|---|
| `GET`, `POST`, `PATCH /me/household` | Who is in it and the caller's own `share_new_trips`; start one; rename it |
| `PUT /me/household/sharing` | `share_new_trips`, and with false `end_shared`: also take back the trips shared so far |
| `POST …/leave`, `…/close`, `…/step-down` | `copies`: people without a login to take a copy of (§6) |
| `POST …/members/{user_id}/manager`, `DELETE …/members/{user_id}` | Name a manager; take a member out |
| `GET`, `POST …/invites`, `DELETE …/invites/{id}`, `POST …/links` | The invitations a household sent; a one-time link, shown once |
| `GET …/incoming`, `POST …/incoming/claim`, `…/{id}/accept`, `…/{id}/decline` | Those the caller was sent |
| `GET /trips/{id}/shares` | `via_household` on `shares`, for the owner and the household; `household` on `choices` |
| `DELETE /trips/{id}/household-shares` | Take one trip back from the household |

`available` on a trip's roster has `household` as well. Every change under `/me/household`, except
to people without a login, takes Run·dere's own app: 403 for an API token or a connected app. So
does reading the invitations a household sent. Saying that a manager or
member is right (SPEC-17 §3.2) is on the web only.

## 10. Tests the build must have

- A two-adult, two-child household on a server where neither adult is an admin.
- For each item in §5, a manager gets a 404 or an empty answer.
- A manager can't act for a member with an account, or for a person in another household.
- Leaving removes automatic shares and nothing else. Joining and leaving twice is clean.
- Turning the setting on doesn't share older trips. *(build)* Nor does joining, being
  confirmed, an import, a trip file, a copy or a hand-over.
- *(build)* Joining, leaving, closing and turning it off at the moment a trip is made, on Postgres.
- A child who gets a login can't open a trip of anyone but the manager who approved it, in the
  household or not, until its owner confirms.
- A manager can't bring in a traveller they don't own.
- A managed account: a manager views the trips it owns and nothing else, can't edit them,
  and can't see one it only travels on. Another household's manager and an admin see
  nothing. After release, a manager sees nothing either.
- A manager can't make a sign-in link for, turn off or delete an account that isn't
  managed, or make anyone an admin. With the server setting off, they can't create one.
- On an address that requires SSO: no account can be created and no sign-in link made, also
  by a manager who is an admin. On another address of that server, both work for a local
  account. An OIDC or proxy account never gets a link. A trusted proxy header stops creation.
- What a manager with only a password made, let somebody into or released doesn't outlive a second step,
  by any credential, whichever way the account left the household or the manager did.
- "Not us" about a released account leaves the one who says it with nothing more than before.
- Someone from SSO or a proxy never lands in an account a manager made by its username.
- Sixty addresses tried with a link, and thirty deletions asked for and cancelled, tell and mail nothing more.
- For every row of §4.2: the role on the web, the API and MCP is the same.
- A removed or deactivated account sees nothing through the household.

## 11. Settled

1. A manager isn't told which members have the sharing setting on. Like any member, they can
   tell from a trip that is shared with them.
2. When parents separate, both may keep the children's profiles, by the copy in §6. A
   managed account stays in the household, with whoever still manages it.
