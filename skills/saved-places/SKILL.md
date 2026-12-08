---
name: rundere-saved-places
description: How to keep the user's Run·dere Places Library — saving Google or Apple Maps places and whole lists, sorting them into lists, and filing them onto a trip undated or as a proposed time — with the Run·dere MCP tools. Use when the user shares Maps places, a Maps or Takeout list, or a Run·dere places CSV, or asks to put saved places on a trip.
---

# Run·dere — Saved places

The **Places Library** is the user's own collection of Maps places they want
to go to, each with what to do there. A place stays in the library after it's
filed onto a trip, so it can go onto other trips too.

## Saving places

- **One Maps place link:** `capture_url(url)`. A Google or Apple Maps place
  link becomes a saved place, with a suggested trip. (A booking link goes to
  the review queue instead.)
- **A list you've read** (for example a Google Takeout export): pick the
  places worth keeping, then `save_places(places, dry_run=true)` first. Show
  the user what it would do, then send it again with `dry_run=false`.
  - Each place needs a full Maps `url`, or a `name` and/or `lat` and `lon`.
    Add `address`, `category`, `notes` and `source_url` when you have them.
  - Give each one `todo` (what to do there) and `priority`: `must` for a
    must-do, `someday` otherwise.
  - It's safe to run twice. A place already saved is skipped, and one the user
    removed stays removed unless they ask to bring it back.
- **A Run·dere CSV file:** `import_places_csv`. It's a dry run by default;
  import for real only once the user agrees.

## Sorting

- `list_place_lists` shows the user's lists. Check it before
  `create_place_list`, because a list with the same name isn't merged.
- `set_saved_place_lists(place_id, list_ids)` sets exactly which lists a place
  is in. To add one list, pass the place's current `list_ids` plus the new one.
- `delete_place_list` keeps the places and only removes the list. Confirm
  with the user first.

## Filing onto a trip

- `list_saved_places` finds places by words, `country`, `city` or
  `priority`. `trip_ids` shows the trips a place is already on, and
  `suggested_trip_id` is only a hint: ask the user if it isn't clear.
- `file_saved_place(place_id, trip_id)`:
  - Without `starts_at`, the place goes on the trip **unscheduled**, for the
    travellers to place later. That's the right choice when the user hasn't
    decided when.
  - With `starts_at`, it's a **proposed** time that someone on the trip locks
    in. It never becomes a booking by itself.
  - Add `notes` for why it's there, and `traveler_ids` if it's only for some
    of them.
  - Filing a place onto a trip it's already on is refused, so a retry never
    adds it twice.
- To plan whole days from saved places, use the `research_itinerary` prompt.
