"""Run·dere — the JSON an archive's schemas leave open, held to its shape
(SPEC-13 §7.7, D-275). For app/archive_rows.py.

A finding's `data`, a journal entry's `values` and a packing plan's notes are kept
as JSON, and pages, the API and MCP read parts of it as text, a number or a list
without looking twice. Here is what each part they read has to be. One of another
kind is left out, or the page that reads it would fail each time it is opened. So is
one that is null: `get("rates", {})` takes that for present. A part nobody reads is
kept as it is.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import date

TEXT_MOST = 200_000                      # characters in one text (100,000 is the API's own most)
NUMBER_MOST = 1e12                       # no temperature, rate or distance is past this
ANY, TEXT, NUMBER, BOOL, DAY, CODE = "any", "text", "number", "bool", "day", "code"
_OUT = object()


class Each(dict):
    """A dict whose keys are data, not names: every value has this shape."""

    def __init__(self, shape):
        super().__init__()
        self.shape = shape


_SOURCE = {"url": TEXT, "title": TEXT}
_PHRASE = {"phrase": TEXT, "meaning": TEXT, "pronunciation": TEXT, "note": TEXT, "source_url": TEXT}
_PLACE = {k: TEXT for k in ("name", "type", "neighborhood", "neighbourhood", "address", "what_to_get",
                            "why", "website", "source_url", "kind", "date_range", "effect", "venue",
                            "matched_interest")} | {"price_tier": NUMBER, "local_specialty": BOOL}

# discovery_findings.data, by the topic that writes the field (discover/resolvers/,
# app/api_v1.py save_research_finding). A page looks a field up whatever the topic
# is, so a field is held to its shape whatever the topic is.
FINDING = {
    # every topic (discover/policy.py)
    "summary": TEXT, "title": TEXT, "agent": TEXT,
    "history": [{"title": TEXT, "body_md": TEXT, "sources": [_SOURCE], "status": TEXT,
                 "resolver": TEXT, "agent": TEXT, "generated_at": TEXT}],
    # currency
    "currency": CODE, "currency_name": TEXT, "date": DAY, "bases": [CODE], "usd_useful": BOOL,
    "rates": Each(Each(NUMBER)),
    # weather
    "mode": TEXT, "humidity_band": TEXT, "high_altitude": BOOL,
    **{k: NUMBER for k in ("high_c", "low_c", "rain_days", "days", "feels_high_c", "feels_low_c",
                           "humidity_pct", "elevation_m", "swing_c")},
    # food, events
    "places": [_PLACE], "local_dishes": [TEXT], "allergy_warnings": [TEXT],
    "impacts": [_PLACE], "notable": [_PLACE],
    # language, language_local
    "languages": [{"code": TEXT, "name": TEXT, "has_phrasebook": BOOL, "generated": BOOL,
                   "widely_spoken": BOOL}],
    "register_summary": TEXT, "greetings": [_PHRASE], "expressions": [_PHRASE], "etiquette": [TEXT],
    # plugs
    "types": [TEXT],
    # safety
    "safety": {"summary": TEXT, "advisories": [{"text": TEXT, "source_url": TEXT}], "scams": [TEXT],
               "corroborated": BOOL},
    "transport": {"summary": TEXT, "public_transit": TEXT, "from_airport": TEXT,
                  "ride_hailing": [TEXT], "apps": [TEXT], "tips": [TEXT], "source_urls": [TEXT]},
}
ITEM_EXTRA = {"heads_up": BOOL, "local_specialty": BOOL, "interest": TEXT}
SOURCES = [_SOURCE]
JOURNAL_VALUES = {"tags": [TEXT]}
PLAN = {"archetypes": [{"id": TEXT, "label": TEXT}], "warnings": [TEXT],
        "tasks": [{"do": TEXT, "note": TEXT, "every_days": NUMBER, "around_day": NUMBER}],
        "manual_archetypes": [TEXT], "bag_ids": [TEXT], "context": {}}


def _is_day(text: str) -> bool:
    try:
        return bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", text)) and bool(date.fromisoformat(text))
    except ValueError:
        return False


def _fits(value, shape: str) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return len(value) <= TEXT_MOST and (
            shape in (ANY, TEXT) or shape == DAY and _is_day(value)
            or shape == CODE and re.fullmatch(r"[A-Z]{3}", value) is not None)
    if isinstance(value, bool):
        return shape in (ANY, BOOL)
    if isinstance(value, (int, float)):
        return shape in (ANY, NUMBER) and -NUMBER_MOST < value < NUMBER_MOST
    return shape == ANY


def shaped(value, shape, lost: Counter):
    """`value` with everything in it that isn't of its shape left out and counted
    in `lost["fields"]`. None when all of it is something else."""
    out = _shaped(value, shape, lost)
    return None if out is _OUT else out


def _shaped(value, shape, lost: Counter):
    if value is None:
        return None
    if shape == ANY and isinstance(value, (dict, list)):
        shape = Each(ANY) if isinstance(value, dict) else [ANY]
    if isinstance(shape, dict) and isinstance(value, dict):
        each = getattr(shape, "shape", None)
        # `Each` is an empty dict, so ask for None and not for truth.
        out = {}
        for k, v in value.items():
            part = shape.get(k, ANY) if each is None else each
            new = _shaped(v, part, lost)
            if new is not _OUT and (new is not None or part == ANY):
                out[k] = new
        return out
    if isinstance(shape, list) and isinstance(value, list):
        rows = [_shaped(v, shape[0], lost) for v in value]
        # Nothing writes an empty place in a list, and a page would read from it.
        return [v for v in rows if v is not _OUT and (v is not None or shape[0] == ANY)]
    if isinstance(shape, str) and _fits(value, shape):
        return value
    lost["fields"] += 1
    return _OUT
