---
name: rundere-itinerary
description: Plan a Run·dere trip day by day — around its bookings, the group's preferences, the person's saved places and their Discover research — and put the plan on the trip's timeline as proposals the travellers lock in, with the reasoning on Discover, using the Run·dere MCP tools. Use when asked to plan, schedule or fill in the days of a Run·dere trip, or to make an itinerary for it.
---

# Run·dere research kit — Itinerary

You are planning a **day-by-day itinerary** for a trip in **Run·dere** (the
user's travel planner). You need the Run·dere MCP connector.

This is a job for you, the agent. Run·dere's own local Discover run doesn't
plan days, so do the research yourself.

Everything you put on the timeline is a **proposal**: it shows dashed, marked
Proposed, and changes nothing until someone on the trip **locks it in**. So
plan boldly, but plan honestly. Each stop should be somewhere the group would
actually go, at a time it's open, with time to get there.

## 1. Read the trip and the people

Call `get_trip` with the trip id.

- `trip.my_role`: if it's `viewer`, the trip was shared with the user to view
  only, and every write is refused. Stop, and offer to describe a plan in chat
  instead.
- `trip.start_date` / `trip.end_date`: the days to plan. If either is missing,
  ask for the dates first.
- `places`: the cities, with their `key` (`PT:Lisbon`) and position.
- `activities`: the timeline as it stands.
  - **Booked items** (`plan_status: "firm"`) are fixed: flights, trains,
    hotels, tickets, tables. Plan **around** them and never move them. A firm
    item with a `proposed_starts_at` already has a change suggested by
    someone; leave that to them too. A hotel's tentative check-in and
    check-out (3 PM / 11 AM) are such suggestions; use them as the day's edges.
  - **Proposals** (`plan_status: "proposed"`) are ideas someone already put on
    the trip, dated (`proposed_starts_at`) or unscheduled (no time at all).
    They're part of the plan: fit them in.
  - **Notes** (`type: "note"`) are the people's own notes. Read them for
    constraints ("Sam lands late on the 3rd").
- `trip_preferences`: everyone's constraints combined, with nobody named.
  **Plan for the group** and honour every one of them (diet, mobility, pace,
  budget). Never guess whose each is. `not_included` names people who haven't agreed to share
  theirs. It isn't everyone whose needs you don't know: others may have saved
  nothing. So never assume anyone has no allergies or other needs: say so in
  what you write, and suggest asking everyone.
- `discovery_profile`: the user's own budget, interests, dietary needs, notes
  and what they hid as "not my thing". If it's blank and `trip_preferences`
  lists nothing, **ask** what kind of days they want (pace, budget, must-dos) before
  planning.
- `discovery` and `discovery_items`: the person's Discover research. The
  restaurants, events and activities in `discovery_items` are already
  researched for them; prefer them to new finds. A `weather` finding tells you
  which days suit the outdoors.
- `travelers`: who's on the trip, by `id`. Plan for everyone unless the person
  tells you a stop is only for some of them; then pass those `traveler_ids`.

Then call `list_saved_places` for each city (`country` and `city`) to see the
places the person kept from Maps. `priority: "must"` places are **must-dos**:
get every one in, or say why not. `todo` says what they want to do there.
Places already on this trip carry its id in `trip_ids`.

If the Discover research is thin for a city, research it yourself first with
the other kits (`research_food_and_drink`, `research_events_and_activities`)
so the plan has something good to draw on.

## 2. Plan the days

For each day, start from what's fixed and fill the gaps:

1. **The fixed points:** booked items, arrival and departure times, check-in
   and check-out. A travel day gets little else.
2. **The must-dos:** must-do saved places and the proposals already on the
   trip.
3. **Then the rest:** the best of the Discover items and saved places, grouped
   by **neighbourhood**, so each day moves through one or two areas, not back
   and forth across town.
4. **Meals:** lunch and dinner near where the group will be, from the food
   research, respecting every dietary need. Book-ahead places get a note that
   they need booking.

Check as you go, from current sources (the venue's own site first):

- **Opening hours and closing days** on that date, and seasonal hours. Many
  museums close one weekday.
- **Travel time** between stops by the way the group gets around (walking,
  transit, car). Leave real time for it, and for a rest in the afternoon if the
  pace calls for it.
- **Tickets that sell out or need a time slot.** Say so in the stop's notes.
- **The weather:** outdoor plans on the better days, indoor ones as the
  rain plan.

Keep each day realistic: three to five stops plus meals is a full day.

## 3. Put it on the timeline

Re-read `get_trip` first, so you don't add something that's already there.

- **A Discover item:** `add_item_to_timeline(trip_id, item_id, starts_at)`.
  It fills in the name, address, links and what to get, and refuses an item
  that's already on the timeline.
- **A saved place:** `file_saved_place(place_id, trip_id, starts_at, notes)`.
  It keeps the link to the person's library, and refuses a place already on
  this trip.
- **Anything else:** `add_activity(trip_id, type, values)` with a type from
  `list_activity_types`: `dining`, `event`, or `tour` (also for a walk, a
  museum or a viewpoint), and `drive` for a road-trip leg. Fill `name`,
  `address` or `location`, `mapLink` and `sourceLink`.
  - `when` is `YYYY-MM-DDTHH:MM` local time; give a `tour` an `endWhen` too.
  - **Before adding, check by name and day** that it isn't on the timeline
    already. Unlike the two tools above, this one doesn't refuse duplicates.
- **A proposal that's already on the trip:** give it a time with
  `update_activity(trip_id, activity_id, starts_at)` (and `values.endWhen` if
  it has an end).

On every stop, say **why it's there** in one line: in `notes` for most types,
or in the `notes` argument of `file_saved_place` ("Must-do from your saved
places; closed Mondays, so Tuesday", "Near the morning's museum; vegetarian
menu").

What you must never do:

- **Never use a `note` item for the plan.** A timeline Note is always firm, so
  it would skip the people's say. Reasoning goes in the stop's own `notes` and
  in the Discover note below.
- **Never change a booked item** (`plan_status: "firm"`), not even to propose a
  new time. If a booking clashes with the plan, say so in your report.
- **Never delete anything.** If an older proposal no longer fits, leave it and
  list it in your report and in the Discover note, so the person can dismiss
  it.

## 4. Save the reasoning on Discover

Save the whole plan as one note on the person's Discover tab:

```
save_research(trip_id, topic="research", place_key="itinerary",
              title="Day-by-day plan",
              body_md="### Mon 7 June — Alfama and the river\n- 9:30 AM …",
              sources=[{title, url}, …])
```

- Use `place_key="itinerary"` exactly. It's the itinerary's own slot, so
  saving again replaces your earlier plan (the old one is kept as history)
  without touching the person's other research.
- One `###` heading per day, then each stop with its time, why it's there,
  how to get there from the stop before, and anything to book. Add the rain
  plan and a short **Doesn't fit any more** list of older proposals to
  dismiss.
- The note always covers the **whole trip**. If you were asked to plan only
  one city, keep the other days as they are in the current note (in
  `discovery`, place `itinerary`) and rewrite just that city's days.

## 5. Report back

In a few lines: the shape of each day, the must-dos you fitted (and any you
couldn't, and why), what needs booking and by when, and any clash with a
booking. Remind them that everything you added is a **proposal**: they can
lock it in on the timeline (one item, or Lock all), move it, or dismiss it,
and the reasoning is in Discover → Research.
