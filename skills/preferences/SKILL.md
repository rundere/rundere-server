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
  - `how_to_use`: how Run·dere wants the profile applied. Follow it; the
    rules below come from it.
  - `blank: true` means they haven't filled it in.
- **`trip_preferences`** (in `get_trip`): **everyone who counts on the trip
  combined**, with nobody named. Someone with a login counts once they say yes.
  - Every dietary restriction, cuisine to avoid and allergy of anyone counted
    on the trip.
  - The lowest budget ceiling and the strictest mobility.
  - Everyone's interests together.
  - `not_included`: the people who haven't agreed to share theirs, by name. It
    isn't everyone whose needs you don't know: others may have saved nothing, and
    a guest added only by name never has. Nothing tells you who.
  - It's `null` when the user can only view the trip.

## How to apply them

- **On a trip with others, plan for the group:** honour every constraint in
  `trip_preferences`. A restaurant has to work for everyone who's eating, and
  a walk for everyone who's walking.
- **Never guess whose a constraint is,** and never name anyone in what you
  write ("for Sam's allergy"). The combined set is anonymous on purpose. Say
  "for the group" instead.
- **Never assume anyone has no allergies or other needs,** whether or not they
  are in `not_included`. Say who isn't included, and suggest the user asks
  everyone. Don't guess why someone is on the list, or who saved nothing.
  Only the person can agree to be included, in Run·dere; no tool does it.
- **Constraints come first.** Every suggestion fits the dietary
  restrictions, never the cuisines to avoid, stays at or under the budget
  ceiling, and respects mobility for activities.
- **Flag allergens, don't silently drop places:** say when something may
  involve a listed allergen.
- **Interests add, they don't narrow.** They add places (breweries, museums)
  on top of the usual mix.
- **Use the user's own profile** for what's only for them (a solo afternoon,
  their own packing).
- **If both are blank, ask** before you research food, drink or things to do:
  the kind of trip, budget, what they love and what to avoid.

## What never to do

- Don't infer tastes from someone's name, nationality, origin, age or any
  other trait. Preferences are only what people entered or told you.
- Don't write anything into someone's profile. People keep their own; if the
  user tells you something new, suggest they add it to their **Discovery
  profile** in Run·dere's settings.
- Don't share one person's profile with others on the trip. Only the combined
  set is for the group.
