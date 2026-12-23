# SPEC-16 — Households

Status: **proposed 2026-12-22 (the owner agreed the outline that day); agreed by
merging. Nothing here is built.** Release: **5.6**. It can move earlier: it depends
only on 5.3's invitations.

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

This replaces the idea of a workspace that owns its members' data, which would have
rewritten ownership on every personal table.

## 3. Who is in one

| | Who | Can |
|---|---|---|
| **Manager** | An account. At least one | Invite and remove members. Add people without a login and set up their homes, preferences and packing. Rename or close the household |
| **Member** | An account | See who is in it. Choose whether to share new trips with it. Leave |
| **Person without a login** | A traveller, not an account | Nothing: they don't sign in |

An account is in at most one household. A household is on one server. A relative on
another server uses a linked trip (SPEC-14).

## 4. What it does

- **Pickers** put household members first when choosing travellers and shares. They count
  as people you know (D-265, D-285).
- **Acting for someone.** A manager can open the home, travel, packing and discovery
  profiles of a person without a login, the pages an admin uses today (`?for=`). An
  admin of the server gets no new access.
- **"Share my new trips with my household"**: each account's own setting, off by default.
  When on, a trip they create or that a booking of theirs creates is shared view-only
  with the household's accounts. The trip page shows it and can turn it off for that trip.
  Existing trips aren't shared.
- Accounts that travel are still added as travellers. View-only sharing doesn't make
  anyone a traveller.

## 5. What it never does

A manager can't see a member's inbox, documents, journal (D-134), packing, preferences or
costs they aren't part of (D-183). They can't open a member's trips that weren't shared,
reset a password, sign in as them, or delete their account. Household membership isn't
shown to anyone outside it.

## 6. Joining, leaving and growing up

- **Joining** takes an invitation from a manager and a yes from the person. By username
  or email on this server, or a one-time link for someone who has no account yet. It
  creates an account only where the server allows that.
- **Leaving, or being removed**, ends the household's automatic shares in both directions.
  Trips they travel on, and shares made by hand, stay. Nothing of theirs is deleted.
- **The last manager** must name another manager or close the household before leaving.
  Closing it removes the group and its automatic shares only. If the last manager's
  account is deleted (D-242), the longest-standing member becomes manager, or the
  household closes if there is none.
- **People without a login stay with the household** when the manager who added them
  leaves, so the other parent keeps them. The one leaving is offered a copy of each. When
  a household closes, each goes to the manager who added them.
- **A child gets a login.** They sign up and claim their traveller, as D-250 does today,
  and a manager approves instead of an admin. From then on it is theirs and no manager can
  edit it. Being on a trip with an account means editing it (D-199), so approval alone
  opens only trips owned by the household's accounts. On any other trip they stay a name
  until that trip's owner confirms.
- **Bringing someone in.** A manager can add a new person, or a traveller without a login
  that they own (D-265). Never someone else's traveller, and never one with an account.

## 7. Children

A person without a login is the simplest way to plan for a child: no account, no email.
Their data is a name, homes, nationality, preferences and packing, entered by a parent.
AI features that use preferences include it only as the trip's combined constraints, as
for anyone (D-251). Whether a child may have an account, from what age and with whose
consent differs by country. That is the operator's rule to set, and a hosted service
settles it per region before opening one.

## 8. Data

| Table | Columns |
|---|---|
| `households` | `id`, `name`, `created_at` |
| `household_members` | `user_id` (unique), `household_id`, `role`, `joined_at` |
| `household_invites` | `household_id`, `user_id` or `email`, `code_hash`, `expires_at`, `created_by` |
| `traveler_identities` | adds `household_id`: a person without a login who belongs to one |
| `users` | adds `share_with_household`, off by default |
| `trip_members` | adds `via_household`: shares to remove when someone leaves |

- **Scope:** new predicates in `app/scope.py`: `household_of`, `can_act_for`. Existing trip
  predicates don't change, because an automatic share is an ordinary share row.
- **Export (SPEC-13 §7.2):** a member's archive holds the household's name and their role.
  A manager's also holds the people without a login, in full.
- **Limits (SPEC-15 §3):** a limit can be set on a household and shared by its accounts.
  Run·dere holds no prices or plans.

## 9. API and apps

`GET /me/household`, invitations, members, and people without a login under
`/api/v1/me/household/…`. Capability: `households`. The existing profile endpoints take
the same "for" person as the web. No MCP tools for membership. Older apps keep working:
nothing they use changes shape.

## 10. Tests the build must have

- A two-adult, two-child household on a server where neither adult is an admin.
- For each item in §5, a manager gets a 404 or an empty answer.
- A manager can't act for a member with an account, or for a person in another household.
- Leaving removes automatic shares and nothing else. Joining and leaving twice is clean.
- Turning the setting on doesn't share older trips.
- A child who gets a login can't open a trip owned outside the household until its owner
  confirms.
- A manager can't bring in a traveller they don't own.
- A removed or deactivated account sees nothing through the household.

## 11. To settle while building

1. Can a manager see which members have the sharing setting on? Proposed: no.
2. When parents separate, may both keep the children's profiles? Proposed: yes, by the
   copy in §6.
