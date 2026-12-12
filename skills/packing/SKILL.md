---
name: rundere-packing
description: How to build and keep up the user's own packing list for a Run·dere trip with its MCP tools — generating it from the timeline, the weather and their packing profile, adding what the plans need, and ticking things off — without undoing what they did by hand. Use when asked to pack for, or check the packing of, a Run·dere trip.
---

# Run·dere — Packing for a trip

Each person on a trip has their **own** packing list. Your tools only ever see
and change the user's own.

## Start from the generated list

- `get_trip` shows the user's current packing list. If it's empty or out of
  date, call `generate_packing(trip_id)`.
- Generating reads the trip's timeline, the weather Discover found and the
  user's packing profile (their bags, templates and home settings), and
  returns the list.
- **Generating again is safe.** Lines the user ticked off, removed or edited
  by hand keep their state, and lines added with `add_packing_item` stay, so
  regenerate after the plans change rather than adding everything yourself.
- Only **booked** timeline items count. A pure proposal doesn't change the
  list until someone locks it in, so say so if the user expects something
  that's still a proposal.

## Then fill the gaps

Read the timeline for what the generated list can't know, and add only what's
missing, with `add_packing_item(trip_id, label, category, quantity)`:

- what specific plans need: a hike, a dress code at a dinner, a swim, snow;
- what the weather finding implies (how it feels, the humidity, the altitude,
  not the air temperature alone);
- documents from the visa and entry research;
- plug adapters from the plugs and voltage finding.

Use a category like `clothing`, `toiletries`, `documents`, `electronics` or
`activity`. Check the list first, so you don't add a second line for
something already on it.

## Keep it tidy

- `update_packing_item` renames a line, changes how many, or moves it to
  another bag.
- `set_packing_status` ticks a line off (`packed`), back on (`draft`), or
  drops it (`removed`). Only tick things off when the user says they're packed.
- The user's bags and templates aren't set through these tools. Mention them
  if the list needs a different bag; don't guess sizes or weights.

## Report back

What you generated or added and why, anything that depends on a proposal not
yet locked in, and the few items most worth checking (documents first).
