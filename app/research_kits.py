"""Research kits (4.5, YONDER-170): reusable agent instructions that research
part of a trip and save it to Discover over MCP. Each kit is a skill folder —
research_kits/<slug>/SKILL.md with a `name`/`description` header — served as
an MCP prompt, over the API, and as a zip to add to agents that take skills.

5.1 (YONDER-419, D-262): the how-to guides in skills/<slug>/SKILL.md are skill
folders too. Every skill, kit or guide, is served over MCP as a skill (Skills
over MCP, app/mcp_skills.py) and as a zip; only the kits are prompts. All of it
is static and versioned in the repo, never generated per user."""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).parent.parent
KITS_DIR = ROOT / "research_kits"
GUIDES_DIR = ROOT / "skills"
KIT, GUIDE = "research_kit", "guide"
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_FRONT = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


@dataclass(frozen=True)
class Kit:
    slug: str                 # folder name, e.g. "food-and-drink"
    name: str                 # skill name from the header
    description: str
    body: str                 # the instructions, header stripped
    text: str                 # the whole SKILL.md
    kind: str = KIT           # KIT (a research kit, also a prompt) or GUIDE
    folder: Path | None = None
    frontmatter: tuple[tuple[str, str], ...] = ()   # the header, in order

    @property
    def title(self) -> str:
        m = re.search(r"^# .*?—\s*(.+)$", self.body, re.M)
        return m.group(1).strip() if m else self.slug.replace("-", " ").capitalize()

    def files(self) -> list[tuple[str, bytes]]:
        """Every file of the skill as (path in the skill, raw bytes), SKILL.md
        first: what the zip holds and what MCP lists as the skill's resources."""
        if self.folder is None:
            return [("SKILL.md", self.text.encode("utf-8"))]
        out = []
        for f in sorted(self.folder.rglob("*")):
            rel = f.relative_to(self.folder).as_posix()
            if f.is_file() and not any(p.startswith(".") for p in rel.split("/")):
                out.append((rel, f.read_bytes()))
        return sorted(out, key=lambda r: (r[0] != "SKILL.md", r[0]))


def _parse(slug: str, text: str, kind: str = KIT, folder: Path | None = None) -> Kit:
    meta: dict[str, str] = {}
    body = text
    m = _FRONT.match(text)
    if m:
        body = text[m.end():]
        for line in m.group(1).splitlines():
            k, sep, v = line.partition(":")
            if sep:
                meta[k.strip()] = v.strip()
    return Kit(slug=slug, name=meta.get("name") or slug,
               description=meta.get("description", ""), body=body.lstrip(), text=text,
               kind=kind, folder=folder, frontmatter=tuple(meta.items()))


def _load(directory: Path, kind: str) -> list[Kit]:
    if not directory.is_dir():
        return []
    out = []
    for d in sorted(directory.iterdir()):
        f = d / "SKILL.md"
        if d.is_dir() and _SLUG.match(d.name) and f.is_file():
            # The bytes as they are on disk (no newline translation), so what
            # MCP serves matches the digest it lists (SEP-2640).
            out.append(_parse(d.name, f.read_bytes().decode("utf-8"), kind, d))
    return out


@lru_cache(maxsize=1)
def all_kits() -> tuple[Kit, ...]:
    """The research kits only: the ones served as `research_*` prompts."""
    return tuple(_load(KITS_DIR, KIT))


@lru_cache(maxsize=1)
def all_skills() -> tuple[Kit, ...]:
    """Every skill Run·dere ships: the research kits, then the guides."""
    return all_kits() + tuple(_load(GUIDES_DIR, GUIDE))


def get(slug: str) -> Kit | None:
    return next((k for k in all_kits() if k.slug == slug), None)


def get_skill(slug: str) -> Kit | None:
    return next((k for k in all_skills() if k.slug == slug), None)


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def zip_bytes(kit: Kit) -> bytes:
    """The kit as a skill zip: <name>/SKILL.md plus any other files in its folder."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, data in sorted(kit.files()):
            z.writestr(f"{kit.name}/{rel}", data)
    return buf.getvalue()


def prompt_text(kit: Kit, trip_id: str, place_key: str | None = None) -> str:
    """The kit as a ready-to-send prompt for one trip (and optionally one city)."""
    scope = (f"Only research the city `{place_key}`." if place_key
             else "Research every city in the trip's `places`.")
    return f"Run·dere trip id: `{trip_id}`. {scope}\n\n{kit.body}"
