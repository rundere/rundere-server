# Run·dere research kits

Reusable instructions that let an AI agent research part of a trip and save it
into Run·dere's Discover tab, using the Run·dere MCP connector
([docs/claude-connector.md](../docs/claude-connector.md)).

| Kit | Saves to | MCP tool it uses |
|---|---|---|
| [`food-and-drink`](food-and-drink/SKILL.md) | Discover → Food & Drink | `save_city_guide(topic="food")` |
| [`events-and-activities`](events-and-activities/SKILL.md) | Discover → Events & Activities | `save_city_guide(topic="events")` |
| [`local-phrases`](local-phrases/SKILL.md) | Discover → Language → Local phrases | `save_phrases` |
| [`safety-and-transport`](safety-and-transport/SKILL.md) | Discover → Safety & Transport | `save_safety` |
| [`visa-and-entry`](visa-and-entry/SKILL.md) | Discover → Practical → Visa | `save_research(topic="visa")` |
| [`trip-budget`](trip-budget/SKILL.md) | Costs → Plan (planned costs, SPEC-10) | `save_budget` |
| [`itinerary`](itinerary/SKILL.md) | The timeline, as proposals (SPEC-8 §16), with the reasoning in Discover → Research | `add_item_to_timeline`, `file_saved_place`, `add_activity`, `save_research(place_key="itinerary")` |

Every kit starts from `get_trip`, researches with the person's
`discovery_profile` (dietary needs, cuisines to avoid, budget, interests,
mobility, their own notes, and what they've hidden as "not my thing"), and
lands as a **draft** they review — nothing goes live unreviewed, and anything
they locked is refused. The itinerary kit's stops land on the timeline as
**proposals** instead, which change nothing until someone on the trip locks
them in (D-254); it never moves a booking. Itineraries are a job for a capable
agent: Run·dere's local Discover run doesn't plan days. With a blank profile,
the kits ask the person first.

## Ways to use them

1. **As MCP skills (D-262).** A client that supports Skills over MCP (SEP-2640)
   gets every kit, and the guides in [`skills/`](../skills/), from the
   connector itself, and loads one when a task needs it. Nothing to download.

2. **As MCP prompts (easiest in Claude).** The Run·dere connector serves each kit
   as a prompt — `research_food_and_drink`, `research_events_and_activities`,
   `research_local_phrases`, `research_safety_and_transport`,
   `research_visa_and_entry`, `research_trip_budget`, `research_itinerary` —
   taking the trip id and optionally a city key. Pick it from the connector's
   prompts and send.
3. **As a skill.** Each folder is a skill: `SKILL.md` with a `name` and
   `description` header. Download it as a zip (`GET /api/v1/research-kits/<kit>.zip`)
   and add it to an agent that supports skills; the agent then uses it whenever
   you ask it to research that part of a trip.
4. **As a plain prompt.** Paste the body of `SKILL.md` into any agent that has
   the Run·dere MCP tools, and add "for trip <id>".

The same kits are listed at `GET /api/v1/research-kits` (and read one with
`GET /api/v1/research-kits/<kit>`), so the Capture page can offer them in-app.

## Writing a new kit

Add `research_kits/<name>/SKILL.md` with the `name`/`description` header. Keep
the shape: read the trip and profile → research → save with the matching tool →
report back. It's picked up automatically by the API and the MCP prompts.
