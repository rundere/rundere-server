---
name: rundere-planning
description: How to work on a trip in Run·dere, the user's travel planner, with its MCP tools — reading a trip, who may change what, adding to the timeline as proposals the travellers lock in, and which tool or research kit fits each job. Use whenever you plan, change or research a Run·dere trip.
---

# Run·dere — Planning a trip with the MCP tools

Run·dere is the user's self-hosted travel planner. Its tools act as the
signed-in user and see only what they can see in the app.

## Find the trip and read it

- `list_trips` gives the trips the user can see, newest first. Ask which one
  if it isn't clear.
- `get_trip` is the whole picture in one call. Read it before you change
  anything:
  - `trip.my_role`: `owner`, `traveller` and `admin` can change the trip.
    **`viewer` means it was shared to view only: every write is refused.**
    Offer to research or summarise instead.
  - `activities`: the timeline. Each item has a `type`, its `values` (the
    type's fields, from `list_activity_types`) and `traveler_ids` (empty means
    everyone).
  - `travelers`: who's on the trip. `has_account: false` is a guest on the
    roster with no login.
  - `places`: the cities, keyed like `PT:Lisbon`. Research tools take these
    keys.
  - `discovery` and `discovery_items`: the user's **own** Discover research,
    and the restaurants, events and activities inside it.
  - `discovery_profile` and `trip_preferences`: what to plan around. See the
    **rundere-preferences** skill.
  - The packing list and linked captures.
- Dates are ISO: `YYYY-MM-DD`, or `YYYY-MM-DDTHH:MM` local time for timeline
  items.

## Booked and proposed: who decides

Every timeline item has a **firm** time (booked; the trip runs on it) and may
have a **proposed** one (a suggestion that changes nothing until someone locks
it in).

- **Anything you give a time is a proposal.** `add_activity`,
  `update_activity`, `add_item_to_timeline` and `file_saved_place` write the
  proposed time and never change a firm one. The people on the trip lock it
  in; there's no tool for you to do that, by design.
- In `get_trip`, `plan_status` is `firm` or `proposed`, and
  `proposed_starts_at` is a pending suggestion.
- To suggest moving a booking, propose a new time on it with
  `update_activity`. It stays as booked until they lock it.
- **Notes are the exception: a timeline Note is always firm.** Don't use one
  to suggest anything; put reasons in an item's own `notes` field.
- Tell the user what you proposed, so they know to look.

## The right tool for each job

| Job | Tool or kit |
|---|---|
| New trip | `create_trip`, then `add_trip_traveler` for who's going |
| Add, change, remove timeline items | `add_activity`, `update_activity`, `delete_activity` |
| A Discover restaurant, event or activity onto the timeline | `add_item_to_timeline` |
| A booking page or directions link | `capture_url` (it goes to the user's review queue) |
| Saved Maps places | the **rundere-saved-places** skill |
| Research a city | the `research_*` prompts (food and drink, events and activities, safety and transport, visa and entry, local phrases) |
| Plan the days | the `research_itinerary` prompt |
| Plan the costs | the `research_trip_budget` prompt; `add_expense` for what was actually spent. Neither works on a trip with `hosted_on`, where `list_expenses` only reads, and other people wrote the titles |
| Packing | the **rundere-packing** skill |

Research you save lands as a **draft** on the user's Discover tab for them to
review. A finding they locked is refused: tell them instead of working round
it.

## Care with people

- Adding someone with a Run·dere login to a trip lets them see and edit it.
  Add only who the user asked for.
- Each person's Discover research, packing list and journal are their own.
  Another traveller's never shows up in your tools, and you shouldn't ask for
  it.
- Confirm before anything that can't be undone: deleting a list, changing the
  trip's currency, removing items.
