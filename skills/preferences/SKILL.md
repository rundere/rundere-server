---
name: rundere-preferences
description: How to plan and research a Run·dere trip around people's preferences — the user's own discovery profile and the trip's combined, unattributed preferences for the whole group — without guessing or naming whose constraint is whose. Use before suggesting food, activities, pace or budget for a Run·dere trip.
---

# Run·dere — Planning around preferences

Run·dere keeps what people like and need as data they enter themselves. Use
it, follow it, and never fill the gaps with guesses about who someone is.

## Two sources

- **`discovery_profile`** (in `get_trip`, or `get_discovery_profile`): the
  **user's own** profile.
  - Dietary restrictions, cuisines to avoid, allergies, budget ceiling, drink
    and activity interests, mobility, nationality and base currency.
  - `notes`: their likes, dislikes and past favourites in their own words.
  - `not_my_thing`: places and events they hid as not for them, across trips.
    Don't suggest those, or close copies of them.
  - `how_to_use`: how Run·dere wants the profile applied. Follow it.
  - `blank: true` means they haven't filled it in.
- **`trip_preferences`** (in `get_trip`): **everyone on the trip combined**,
  with nobody named.
  - Every dietary restriction, cuisine to avoid and allergy of anyone counted
    on the trip.
  - The lowest budget ceiling and the strictest mobility.
  - Everyone's interests together.
  - It's `null` when the user can only view the trip.

## How to apply them

- **On a trip with others, plan for the group:** honour every constraint in
  `trip_preferences`. A restaurant has to work for everyone who's eating, and
  a walk for everyone who's walking.
- **Never guess whose a constraint is,** and never name anyone in what you
  write ("for Sam's allergy"). The combined set is anonymous on purpose. Say
  "for the group" instead.
- **Allergies and dietary needs are hard limits.** Say how a place handles
  them, or leave it out. Interests and budget are a guide: one splurge can be
  fine if you say so.
- **Use the user's own profile** for what's only for them (a solo afternoon,
  their own packing).
- **If both are blank, ask** before you research food, drink or things to do:
  the kind of trip, budget, what they love and what to avoid.

## What never to do

- Don't infer preferences from someone's name, nationality, origin, age or
  any other trait. Preferences are only what people entered or told you.
- Don't write anything into someone's profile. People keep their own; if the
  user tells you something new, suggest they add it on their account page.
- Don't share one person's profile with others on the trip. Only the combined
  set is for the group.
