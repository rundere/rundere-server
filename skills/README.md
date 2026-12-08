# Run·dere skills

How-to guides for AI agents that use the Run·dere MCP connector
([docs/claude-connector.md](../docs/claude-connector.md)). Each folder is a
skill: `SKILL.md` with a `name` and `description` header.

| Skill | What it covers |
|---|---|
| [`rundere-planning`](planning/SKILL.md) | Reading a trip, who may change what, proposing rather than booking (D-254), which tool fits each job |
| [`rundere-preferences`](preferences/SKILL.md) | The user's profile and the trip's combined preferences (D-251) |
| [`rundere-packing`](packing/SKILL.md) | The user's own packing list |
| [`rundere-saved-places`](saved-places/SKILL.md) | The Places Library and filing places onto trips |

They're served, with the [research kits](../research_kits/README.md), as MCP
skills (SEP-2640, D-262) to clients that support them, and as zips at
`GET /api/v1/skills/{slug}.zip`. Unlike the research kits, they aren't MCP
prompts.

Skills are static and reviewed like code: never put user data or anything
per-user in one. A new folder here is picked up automatically.
