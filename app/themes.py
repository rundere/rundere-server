"""Run·dere travel themes on the server (SPEC-8 §15, D-237–D-240).

A theme is a package under `design/themes/<id>/`; `scripts/build_tokens.py`
writes their manifest to `design/themes/themes.json`. The server never keeps
its own list of themes: the ids a person may choose are whatever the manifest
holds, so a new package needs no migration and no app release (D-240).

- `ids()`: the theme ids the manifest offers (always includes `base`).
- `resolve(ui_theme)`: the concrete theme to draw for a stored id: itself, or
  Base for an unknown or removed one (D-240).
- `for_account(user)`: the theme to draw for a person, modes included: Surprise
  me (`random`, D-257) rotates by their own day or week; a removed theme falls
  back to the server's default (D-258), then Base.
- `manifest(base_url)`: the manifest for `GET /api/v1/themes`, with absolute
  URLs for each travel theme's fixed-colour scene files (SVG, and PNG at 2x and 3x, D-245).
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

log = logging.getLogger("rundere.themes")

BASE = "base"
# Modes `ui_theme` may hold instead of a package id (D-240, D-257). Never package
# ids: the manifest ignores a package that takes one of these names.
RANDOM = "random"            # Surprise me (D-257)
NEXT_TRIP = "next-trip"      # Match my next trip (D-259)
MODES = (RANDOM, NEXT_TRIP)
EVERY = ("day", "week")      # how often Surprise me moves on (D-257)
DEFAULT_KEY = "appearance.default_theme"     # server_settings (D-258)
THEMES_DIR = Path(__file__).resolve().parent.parent / "design" / "themes"
MANIFEST = THEMES_DIR / "themes.json"
# Where main.py serves design/themes/ (scene SVGs for the apps, D-239).
STATIC_PREFIX = "/brand/themes"


@lru_cache(maxsize=1)
def _load() -> dict:
    """The generated manifest, read once. A missing or unreadable manifest
    leaves only Base, so the server still runs (and everyone gets Base)."""
    try:
        data = json.loads(MANIFEST.read_text())
        themes = [t for t in data.get("themes", []) if isinstance(t, dict) and t.get("id")
                  and t["id"] not in MODES]
    except (OSError, ValueError):
        themes = []
    if not any(t["id"] == BASE for t in themes):
        themes.insert(0, {"id": BASE, "name": "Base", "kind": "base", "version": 1,
                          "description": "", "tags": [], "modes": {}})
    return {"version": 1, "themes": themes}


def ids() -> list[str]:
    return [t["id"] for t in _load()["themes"]]


def is_known(theme_id: str | None) -> bool:
    return bool(theme_id) and theme_id in ids()


def is_choice(value: str | None) -> bool:
    """What a person (or an admin, for the default) may store in `ui_theme`: a
    package id, Surprise me (D-257) or Match my next trip (D-259)."""
    return is_known(value) or value in MODES


def is_fallback(value: str | None) -> bool:
    """What Match my next trip may fall back to (`theme_fallback`, D-259): a
    package id or Surprise me, never itself."""
    return is_known(value) or value == RANDOM


def resolve(ui_theme: str | None) -> str:
    """D-240: a stored package id, or Base when the package is gone. Modes need
    the person: see `for_account`."""
    return ui_theme if is_known(ui_theme) else BASE


def period_index(day: date, every: str) -> int:
    """Which Surprise me period `day` falls in (D-257): the day itself, or the
    week starting on Monday. Ordinals, not ISO week numbers, so the count never
    resets at New Year and two periods in a row always differ by one."""
    if every == "week":
        return (day - timedelta(days=day.weekday())).toordinal() // 7
    return day.toordinal()


def rotation(user_id: str, day: date, every: str = "day") -> str | None:
    """The person's Surprise me theme for the period holding `day` (D-257): the
    travel packages in manifest order, from an offset fixed per person, one step
    per period, so consecutive periods differ while there are two or more. A
    stable hash (not Python's per-process `hash`), so every worker agrees.
    None when the manifest offers no travel theme."""
    pool = [t for t in ids() if t != BASE]
    if not pool:
        return None
    offset = int(hashlib.sha256(str(user_id).encode()).hexdigest()[:8], 16)
    return pool[(offset + period_index(day, every if every in EVERY else "day")) % len(pool)]


def default_choice(session) -> str:
    """The server's default theme for new accounts (D-258): an admin's choice,
    checked against the manifest; Base until one is made or when it's gone."""
    from app.models import ServerSetting
    try:
        row = session.get(ServerSetting, DEFAULT_KEY)
    except Exception:  # noqa: BLE001 - a theme never breaks a page
        return BASE
    value = (row.value if row else "") or BASE
    return value if is_choice(value) else BASE


def set_default_choice(session, value: str, user) -> None:
    """Save an admin's default theme (D-258). Accounts made from now on start
    with it; existing ones keep theirs."""
    from datetime import datetime, timezone

    from app.models import ServerSetting
    if not is_choice(value):
        raise ValueError(f"unknown theme {value!r}")
    row = session.get(ServerSetting, DEFAULT_KEY) or ServerSetting(key=DEFAULT_KEY)
    row.value = value
    row.updated_by = getattr(user, "id", None)
    row.updated_at = datetime.now(timezone.utc)
    session.add(row)
    session.commit()


def for_account(user, session=None, *, today: date | None = None) -> str:
    """The theme to draw for `user` (D-240, D-257, D-258, D-259). A package id is
    drawn as it is and needs no lookup. Surprise me reads the person's own date
    (their travel-profile zone, D-187). Match my next trip draws the next trip's
    theme, else the person's `theme_fallback`. A removed package falls back to
    the server's default, then Base. Never raises: a page always gets a theme."""
    if user is None:
        return BASE
    stored = getattr(user, "ui_theme", None) or BASE
    if is_known(stored):
        return stored
    own = session is None
    try:
        if own:
            from app.db import SessionLocal
            session = SessionLocal()
        from app import clock
        # A mode, or a removed package: the server's default (itself maybe a mode).
        choice = stored if stored in MODES else default_choice(session)
        if choice == NEXT_TRIP:
            from app import trip_themes
            from app.trips import nextup
            now = nextup.now_key(clock.now_for(session, user))
            got = trip_themes.for_next_trip(session, user, now)
            if got:
                return got
            # No trip decides: the person's own theme, else the server's default
            # (never Match my next trip again).
            fb = getattr(user, "theme_fallback", None)
            choice = fb if is_fallback(fb) else default_choice(session)
            if choice == NEXT_TRIP:
                choice = BASE
        if choice != RANDOM:
            return resolve(choice)
        if today is None:
            today = date.fromisoformat(clock.today_for(session, user))
        return rotation(getattr(user, "id", ""), today,
                        getattr(user, "theme_every", None) or "day") or BASE
    except Exception:  # noqa: BLE001 - a theme never breaks a page
        log.warning("theme: could not resolve %r, using Base", stored, exc_info=True)
        return BASE
    finally:
        if own and session is not None:
            session.close()


def manifest(base_url: str) -> dict:
    """The manifest with each travel theme's scene files as absolute URLs, so an
    app can fetch a theme newer than its build (D-240). Base has no scenery."""
    base_url = base_url.rstrip("/")
    out = []
    for t in _load()["themes"]:
        item = {k: t.get(k) for k in ("id", "name", "kind", "version", "description")}
        item["tags"] = list(t.get("tags") or [])
        # D-260: false for a theme people choose but Match my next trip never
        # proposes (Work). Server-side only: ThemeOut leaves it out of the API.
        item["match"] = t.get("match", True) is not False
        item["modes"] = t.get("modes") or {}
        scene = t.get("scene")
        if scene:
            png = scene.get("png") or {}

            def png_url(mode: str, scale: str) -> str | None:
                path = (png.get(mode) or {}).get(scale)
                return f"{base_url}{STATIC_PREFIX}/{path}" if path else None

            item["scene"] = {
                "title": scene.get("title", ""),
                "light_url": f"{base_url}{STATIC_PREFIX}/{scene['light']}",
                "dark_url": f"{base_url}{STATIC_PREFIX}/{scene['dark']}",
                # D-245: PNG at 2x and 3x, for apps that can't draw a fetched SVG.
                "light_png_url": png_url("light", "2x"), "dark_png_url": png_url("dark", "2x"),
                "light_png_3x_url": png_url("light", "3x"), "dark_png_3x_url": png_url("dark", "3x"),
            }
        else:
            item["scene"] = None
        out.append(item)
    return {"version": _load()["version"], "themes": out}


# --------------------------------------------------------------------------- web (6b)
def for_user(user) -> dict:
    """What a signed-in page draws: the resolved theme id (D-240) and whether
    the scenery floor shows (D-239: a person's switch, and Base has none)."""
    tid = for_account(user) if user is not None else BASE
    scenery = getattr(user, "scenery", True) if user is not None else False
    return {"id": tid, "scenery": bool(scenery) and tid != BASE and scene(tid) is not None}


def for_request(request) -> dict:
    """Jinja global: the theme for the page's signed-in user. Signed-out pages,
    the auth card and the trip PDF never call this, so they stay Base (D-237)."""
    if not request:
        return for_user(None)
    user = getattr(getattr(request, "state", None), "user", None)
    if user is None:
        # With sign-in optional (TX_AUTH_REQUIRED off) the gate doesn't set
        # request.state.user, but a signed-in person still has a theme.
        try:
            from app import authn
            user = authn.current_user_optional(request)
        except Exception:  # noqa: BLE001 - page chrome must render regardless
            user = None
    return for_user(user)


_SVG_OPEN = "<svg "


@lru_cache(maxsize=32)
def scene(theme_id: str):
    """The token-coloured scene.svg, inline, so one file draws day and night
    from the rd-scene-* tokens (D-239). Decorative: hidden from assistive tech.
    None when the package has no scene (Base, or an unreadable file)."""
    from markupsafe import Markup
    if theme_id not in ids():
        return None
    t = next(t for t in _load()["themes"] if t["id"] == theme_id)
    rel = (t.get("scene") or {}).get("svg")
    if not rel:
        return None
    try:
        svg = (THEMES_DIR / rel).resolve()
        if THEMES_DIR not in svg.parents:          # the manifest is ours, but stay inside it
            return None
        text = svg.read_text()
    except OSError:
        return None
    start = text.find(_SVG_OPEN)
    if start < 0:
        return None
    text = text[start:]
    text = _SVG_OPEN + 'class="rd-floor-art" aria-hidden="true" focusable="false" ' + \
        text[len(_SVG_OPEN):]
    return Markup(text)


def picker() -> list[dict]:
    """Account › Appearance: every theme with a few swatch colours per mode."""
    out = []
    for t in _load()["themes"]:
        modes = t.get("modes") or {}

        def sw(mode, t=t, modes=modes):
            c = (modes.get(mode) or {}).get("color") or {}
            return {k: c.get(k, "") for k in ("bg", "surface", "accent", "highlight", "text")}
        out.append({"id": t["id"], "name": t.get("name", t["id"]),
                    "description": t.get("description", ""),
                    "light": sw("light"), "dark": sw("dark"),
                    "has_scene": bool(t.get("scene"))})
    return out
