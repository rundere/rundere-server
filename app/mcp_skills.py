"""Skills over MCP (5.1, YONDER-419, D-262): Run·dere's skills, served to MCP
clients that support the skills extension (SEP-2640, `io.modelcontextprotocol/skills`).

Every skill in app/research_kits.py, research kit or guide, is listed by
`skills/list`, described by `skills/get`, and its files are plain resources at
`skill://rundere/<name>/<file>` that `resources/read` returns. A client without
the extension never calls the two methods, so it sees the same tools and
prompts as before (D-146). There's no `resources/directory/read`
(`directoryRead` stays off): a skill's file list is its whole manifest.

The skills are static files in the repo, reviewed like code. Nothing here reads
the caller or their data, so every answer is the same for everyone (D-262)."""
from __future__ import annotations

import mimetypes
from typing import Any

from mcp.server.extension import Extension, MethodBinding, ResourceBinding
from mcp.server.mcpserver.resources import TextResource
from mcp.shared.exceptions import MCPError
from mcp_types import PaginatedRequestParams, RequestParams
from mcp_types.jsonrpc import INVALID_PARAMS

from app import research_kits

EXTENSION_ID = "io.modelcontextprotocol/skills"
AUTHORITY = "rundere"
# Skills change only with a deploy, and hold no user data, so a client may
# keep the list for an hour and share it across sign-ins.
_CACHE = {"ttlMs": 3_600_000, "cacheScope": "public"}


class GetSkillParams(RequestParams):
    uri: str


def skill_root(kit) -> str:
    """The skill's path: its last segment is its name, as SEP-2640 requires."""
    return f"skill://{AUTHORITY}/{kit.name}"


def skill_uri(kit) -> str:
    return f"{skill_root(kit)}/SKILL.md"


def entry(kit) -> dict[str, Any]:
    """One skill as `skills/list` and `skills/get` give it: its SKILL.md URI,
    its header as written, and every file with its digest and size."""
    return {"uri": skill_uri(kit),
            "frontmatter": dict(kit.frontmatter),
            "resources": [{"uri": f"{skill_root(kit)}/{rel}",
                           "digest": research_kits.digest(data), "size": len(data)}
                          for rel, data in kit.files()]}


def _mime(rel: str) -> str:
    if rel.endswith(".md"):
        return "text/markdown"
    return mimetypes.guess_type(rel)[0] or "text/plain"


class Skills(Extension):
    identifier = EXTENSION_ID

    def resources(self) -> list[ResourceBinding]:
        out = []
        for kit in research_kits.all_skills():
            for rel, data in kit.files():
                is_md = rel == "SKILL.md"
                out.append(ResourceBinding(TextResource(
                    uri=f"{skill_root(kit)}/{rel}",
                    name=kit.name if is_md else rel,
                    description=kit.description if is_md else None,
                    mime_type=_mime(rel), text=data.decode("utf-8"))))
        return out

    def methods(self) -> list[MethodBinding]:
        return [MethodBinding("skills/list", PaginatedRequestParams, _list),
                MethodBinding("skills/get", GetSkillParams, _get)]


async def _list(ctx, params) -> dict[str, Any]:
    # A handful of skills: one page, no cursor.
    return {"resultType": "complete",
            "skills": [entry(k) for k in research_kits.all_skills()], **_CACHE}


async def _get(ctx, params: GetSkillParams) -> dict[str, Any]:
    kit = next((k for k in research_kits.all_skills() if skill_uri(k) == params.uri), None)
    if kit is None:
        raise MCPError(INVALID_PARAMS, f"no skill at {params.uri}")
    return {"resultType": "complete", "skill": entry(kit), **_CACHE}
