"""Every field of an archive, holding what nobody would type (SPEC-13 §7.7, D-275).

The schemas say which values may arrive. This puts odd ones in each field of each file:
other kinds, huge and negative numbers, long and strange text, nested values. It imports
them and then opens every page, API read, MCP read, archive and PDF of that account. None
may fail, take long or be large, or one file would close an account to its owner.

A value a trip or a row may not hold is left out before it, so the ones that come through
are together in a few trips and many rows. The choice is random with a fixed seed, and a
failure names the seed. To run it for longer:

    TX_IMPORT_ROUNDS=40 TX_IMPORT_SEED=7 pytest tests/test_archive_import_generated.py
"""
import asyncio
import copy
import json
import os
import random
import re
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402
from jsonschema import Draft202012Validator  # noqa: E402

from app import archive_rows, archive_shapes, authn, confirm, import_jobs, mcp_server  # noqa: E402
from app import models as m  # noqa: E402
from app.archive_read import BadArchive  # noqa: E402
from app.archive_read import schema as schema_of  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.trips.types import TRIP_ACTIVITY_TYPES  # noqa: E402
from test_archive_import import (PW, _change, _export, _files, _offer, _user,  # noqa: E402,F401
                                 _web, env, sent)

SEED = int(os.environ.get("TX_IMPORT_SEED", "1"))
ROUNDS = int(os.environ.get("TX_IMPORT_ROUNDS", "1"))
SECONDS, BYTES = 10, 12 * 1024 * 1024    # for one page; a busy machine is slow

LONG = "Fjord " * 4000
TEXTS = ["", " ", "x", LONG, "=HYPERLINK(\"https://x.test\")", "@SUM(1)", "+1", "-1", "0", "٣", "1" * 30,
         "<script>alert(1)</script>", "</textarea><img src=x onerror=alert(1)>", "{{ 7*7 }}{% x %}",
         "'\"`\\", "javascript:alert(1)", "http://[", "https://[::1", "https://x.test/%zz?<b>",
         "https://", "\u202eevil\u200b", "\U0001f600" * 90, "e\u0301" * 300, "\n\n\t", "\r\nX: y", "%s%n{0}",
         "NaN", "Infinity", "None", "null", "XXX", "EUR", "ZZ", "en", "2031-02-30", "2031-06-02",
         "9999-12-31", "0001-01-01", "2031-06-02T25:00", "2031-06-02T10:00", "9999-12-31T23:59:59Z",
         "0001-01-01T00:00:00Z", "2031-06-02T10:00:00Z", "2031-06-02T10:00:00+14:00", "Europe/Oslo",
         "../../etc/passwd", "a" * 64, "| a | b |\n|---|---|", "[x](javascript:alert(1))", "# " * 500]
NUMBERS = [0, -1, 1, 3, 2.0, 0.5, -0.0, 99, 10**9, 2**31 - 1, -2**31, 2**31, 2**63, 10**15, 10**400,
           -10**400, 1e308, -1e308, 5e-324, 250_000_000, 91, -181]
ODD = [None, True, False, [], {}, [None], [[[]]], [{}], {"a": {"b": [1, None]}}, [5, "x", None],
       ["x"] * 50, {"": ""}, {"items": 5, "keys": "x", "get": None}, [1.5, {"a": []}]]


def _known(shape) -> list[str]:
    """Every name app/archive_shapes.py knows, at any depth: what the app reads."""
    if isinstance(shape, list):
        return _known(shape[0])
    if not isinstance(shape, dict):
        return []
    return [*shape, *(k for v in [*shape.values(), getattr(shape, "shape", None)] for k in _known(v))]


NAMES = sorted({*_known(archive_shapes.FINDING), *_known(archive_shapes.PLAN), "tags", "heads_up",
                "local_specialty", "interest", "per_EUR", "per_USD", "NOK", "questionnaire",
                "dietary", "food", "budget_ceiling", "interests", "bags", "style"})


class Odd:
    def __init__(self, seed: int):
        self.r = random.Random(seed)

    def any(self, deep: int = 3):
        pick = self.r.random()
        if deep and pick < 0.3:
            return {self.r.choice(NAMES): self.any(deep - 1) for _ in range(self.r.randint(1, 8))}
        if deep and pick < 0.45:
            return [self.any(deep - 1) for _ in range(self.r.randint(1, 4))]
        return copy.deepcopy(self.r.choice(self.r.choice((TEXTS, NUMBERS, ODD))))

    def shaped(self, shape):
        """Nearly what the app stores, so that one wrong part is reached at all."""
        if self.r.random() < 0.05:
            return None
        if self.r.random() < 0.25:
            return self.any()
        if isinstance(shape, dict):
            inner = getattr(shape, "shape", None)
            keys = ["NOK", "per_EUR", "per_USD", ""] if inner is not None else list(shape)
            return {k: self.shaped(shape[k] if inner is None else inner)
                    for k in keys if self.r.random() < 0.7}
        if isinstance(shape, list):
            return [self.shaped(shape[0]) for _ in range(self.r.randint(0, 3))]
        return self.r.choice({"number": NUMBERS, "bool": [True, False], "code": ["NOK", "EUR"],
                              "day": ["2031-06-02"]}.get(shape, TEXTS))

    def fits(self, schema: dict, tries: int = 40):
        """An odd value that this part of the schema lets through, or no value."""
        check = Draft202012Validator(schema)
        for _ in range(tries):
            value = self.any()
            if check.is_valid(value) and (value is None or not _is_whole(schema, value)):
                return [value]
        return [self.r.choice(schema["enum"])] if "enum" in schema else []


def _is_whole(schema: dict, value) -> bool:
    """Would this empty a list or an object whose parts are tried one by one?"""
    return bool(schema.get("properties") or schema.get("items")) and not value


def _parts(value, schema: dict, path=()):
    """(path, schema) of every field in `value`, as its schema has them."""
    yield path, schema
    if isinstance(value, dict):
        for key, sub in (schema.get("properties") or {}).items():
            if key in value:
                yield from _parts(value[key], sub, (*path, key))
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            for key in value:
                yield from _parts(value[key], extra, (*path, key))
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        for n, row in enumerate(value):
            yield from _parts(row, schema["items"], (*path, n))


def _put(doc, path, value):
    for key in path[:-1]:
        doc = doc[key]
    doc[path[-1]] = value


# Changing these makes another archive of it, which other tests refuse.
_FIXED = {"id", "sha256", "path", "person", "ref", "payer", "traveller", "is_me", "server_id",
          "shared_with_me", "my_role", "format", "trip_id", "place_id", "place_key"}


def _rich(doc: dict, odd: Odd) -> dict:
    """The full trip with an item of every type and a finding of every topic."""
    doc = copy.deepcopy(doc)
    for n, (kind, spec) in enumerate(TRIP_ACTIVITY_TYPES.items()):
        fields = archive_rows.FIELDS[kind]
        item = copy.deepcopy(doc["timeline"][0])
        item.update(id=f"kind-{n}", type=kind, geo=None, proposal=None, starts_at="2031-06-03T10:00")
        item["values"] = {k: odd.r.choice([t for t in TEXTS if t != LONG]) for k in (*fields.always, *fields.booking, *fields.notes)
                          if k not in archive_rows.TIMES}
        doc["timeline"].append(item)
    from app.trips.routes import TOPIC_ORDER
    first = doc["discover"]["findings"][0]
    doc["discover"]["findings"] = []
    for topic in TOPIC_ORDER:
        for place in ("NO", "NO:Bodø", "NO:Å" + "x" * 90):
            f = copy.deepcopy(first)
            f.update(topic=topic, place_key=place, data=odd.shaped(archive_shapes.FINDING))
            for n, i in enumerate(f["items"]):
                i.update(id=f"{topic}-{place}-{n}"[:60], topic=topic, place_key=place, extra=odd.shaped(archive_shapes.ITEM_EXTRA))
            doc["discover"]["findings"].append(f)
    return doc


def _fit(doc: dict) -> bool:
    if not all(archive_rows._name(p["name"]) for p in doc["travellers"]):
        return False
    doc = copy.deepcopy(doc)
    refs = {p["ref"]: n for n, p in enumerate(doc["travellers"], start=1)}
    try:
        archive_rows.trip_rows(doc, m.User(id="0" * 36), refs, None, lambda kind, origin: None)
    except archive_rows.Unfit:
        return False
    return True


def _trips(doc: dict, odd: Odd) -> list[dict]:
    """ROUNDS trips, each with an odd value in as many fields as one trip can hold."""
    shape, out = schema_of("trip"), []
    for n in range(ROUNDS):
        trip = _rich(doc, odd)
        assert _fit(trip)
        parts = [p for p in _parts(trip, shape) if p[0] and p[0][-1] not in _FIXED
                 and not isinstance(p[0][-1], int)]
        odd.r.shuffle(parts)
        parts.sort(key=lambda p: -len(p[0]))             # the inner ones first
        wanted, bare = [], {**trip, "timeline": [], "expenses": [], "planned_costs": [], "rates": [],
                            "my_comments": [], "packing": None,
                            "discover": {**trip["discover"], "findings": []}}
        for path, sub in parts:
            # A type nobody knows is left out, and so would all that is under it be.
            if path[-1] == "type" and odd.r.random() < 0.9 or len(path) < 2 and path[0] in (
                    "timeline", "travellers", "discover", "expenses"):
                continue
            wanted += [(path, value) for value in odd.fits(sub) if _alone(trip, bare, path, value)]
        trip, held = _held(trip, wanted)
        assert held > 60, f"only {held} fields hold something odd"
        trip["id"] = f"odd-trip-{n}"
        trip["name"] = (trip["name"] if trip["name"].strip() else "Odd")
        out.append(trip)
    return out


def _alone(trip: dict, bare: dict, path: tuple, value) -> bool:
    """Does a trip with only that row on it hold the value? Quick to ask."""
    where = path[:2] if path[0] == "discover" else path[:1]
    at = len(where)
    if len(path) <= at or not isinstance(path[at], int):
        return True
    rows = trip["discover"]["findings"] if at == 2 else trip[path[0]]
    row = copy.deepcopy(rows[path[at]])
    _put(row, path[at + 1:], copy.deepcopy(value))
    small = {**bare, "discover": {**bare["discover"], "findings": [row]}} if at == 2 \
        else {**bare, path[0]: [row]}
    return _fit(small)


def _held(trip: dict, wanted: list) -> tuple[dict, int]:
    """`trip` with those of `wanted` that it can hold: all, or what each half can."""
    if not wanted:
        return trip, 0
    new = copy.deepcopy(trip)
    for path, value in wanted:
        try:
            _put(new, path, copy.deepcopy(value))
        except (KeyError, IndexError, TypeError):        # what it was in is odd by now
            pass
    if _fit(new):
        return new, len(wanted)
    if len(wanted) == 1:
        return trip, 0
    half = len(wanted) // 2
    trip, first = _held(trip, wanted[:half])
    trip, second = _held(trip, wanted[half:])
    return trip, first + second


def _many(row: dict, shape: dict, odd: Odd, name: str) -> list[dict]:
    """`row` again and again, with one odd value in each: `ROUNDS` times two for a field."""
    out = []
    for path, sub in _parts(row, shape):
        if not path or path[-1] in _FIXED or "origins" in path:
            continue
        for value in [v for _ in range(ROUNDS * 2) for v in odd.fits(sub)]:
            new = copy.deepcopy(row)
            _put(new, path, value)
            # A person without a name is no archive, and the other test sees to that.
            if "person" not in new or archive_rows._name(new["name"]):
                out.append(new)
    for n, new in enumerate(out):
        for key in ("id", "place_key"):
            if key in new:
                new[key] = f"{name}-{key}-{n}"
        if "person" in new:
            new["person"] = f"p{9000 + n}"
    return out


def _archive(sent, seed: int) -> tuple[bytes, int]:
    odd, files = Odd(seed), _files(sent["zip"])
    docs = {n: json.loads(b) for n, b in files.items() if n.endswith(".json")}
    full = next(d for n, d in docs.items() if n.startswith("trips/") and d["name"] == "Lofoten by ferry")
    lists = {"journal.json": ("entries",), "places.json": ("places", "lists"), "people.json": ("people",),
             "captures.json": ("captures",), "profile/packing.json": ("inventory", "templates", "bags")}
    new, rows = {}, 0
    for path, keys in lists.items():
        doc, shape = docs[path], schema_of(archive_rows._FILES[path])
        for key in keys:
            more = [r for k, row in enumerate(doc[key][:2]) for r in _many(
                row, shape["properties"][key]["items"], odd, f"{key}{k}")]
            rows += len(more)
            doc[key] += [{**r, "id": f"{r['id']}-{n}"} if "id" in r else {**r, "person": f"p{9000 + n}"}
                         for n, r in enumerate(more)]
        new[path] = doc
    for e in new["journal.json"]["entries"][::3]:
        e["values"] = odd.shaped(archive_shapes.JOURNAL_VALUES)
        if not isinstance(e["values"], dict):
            e["values"] = {"tags": e["values"]}
    for path in ("profile/discovery.json", "profile/packing.json"):
        doc = new.setdefault(path, docs[path])
        doc["profile"]["values"] = {k: odd.any() for k in [*doc["profile"]["values"], *NAMES]}
    for d in docs["documents/index.json"]["documents"]:
        d["filename"] = odd.r.choice([t for t in TEXTS if len(t) < 200])
    new["documents/index.json"] = docs["documents/index.json"]
    trips = _trips(full, odd)
    return _rebuilt(sent["zip"], new, trips), rows


def _rebuilt(data: bytes, new: dict, trips: list[dict]) -> bytes:
    from test_archive_import_attack import _packed
    files = {**_files(data), **{p: json.dumps(d).encode() for p, d in new.items()},
             **{f"trips/{t['id']}.json": json.dumps(t).encode() for t in trips}}
    return _packed(files)


# --------------------------------------------------------------------------- opening everything
# Only another service answers these, or they are another kind of page.
_ELSEWHERE = ("/oidc/", "/oauth/", "/.well-known", "/adventurelog", "/mcp", "/static", "/brand",
              "/tiles/", "/link/", "/household/join", "/confirm/sso", "/reset/", "/jobs/", "/batch/",
              "/account/export/{", "/account/import/{", "/trips/import/{", "/research-kits/{",
              "/skills/{", "/move")


def _gets() -> set[str]:
    out = set()

    def walk(routes):
        for r in routes:
            if "GET" in (getattr(r, "methods", None) or ()):
                out.add(r.path)
            elif hasattr(r, "original_router"):
                walk(r.original_router.routes)
    walk(app.routes)
    return {p for p in out if not any(e in p for e in _ELSEWHERE)}


def _ids(user) -> dict[str, list[dict]]:
    """For each path parameter, the rows of theirs that can stand there."""
    with SessionLocal() as s:
        def rows(model, *more, **by):
            return [dict(zip(("id", *more), r)) for r in s.query(
                model.id, *(getattr(model, k) for k in more)).filter_by(**by).order_by(model.id)]
        trips = rows(m.Trip, owner_id=user.id)
        mine = [t["id"] for t in trips]

        def on(model, name, *more):
            return [{"trip_id": r[1], name: r[0], **dict(zip(more, r[2:]))} for r in s.query(
                model.id, model.trip_id, *(getattr(model, k) for k in more))
                .filter(model.trip_id.in_(mine)).order_by(model.id)]
        return {
            "trip": [{"trip_id": t} for t in mine],
            "fid": on(m.DiscoveryFinding, "fid"), "activity_id": on(m.TripActivity, "activity_id"),
            "discovery": on(m.DiscoveryItem, "item_id"), "plan": on(m.TripBudgetItem, "item_id"),
            "expense_id": on(m.TripExpense, "expense_id"),
            "day": [{"trip_id": t, "day": d} for t in mine for d in ("2031-06-02", "2031-06-03")],
            "review": [{"item_id": r["id"]} for r in rows(m.TravelItem, owner_id=user.id)],
            "place_id": [{"place_id": r["id"]} for r in rows(m.SavedPlace, owner_id=user.id)],
            "entry_id": [{"entry_id": r["id"]} for r in rows(m.JournalEntry, owner_id=user.id)],
            "doc_id": [{"doc_id": r["id"]} for r in rows(m.Document, owner_id=user.id)],
            "template_id": [{"template_id": r["id"]} for r in rows(m.PackingTemplate, user_id=user.id)]}


def _stands_for(path: str) -> str | None:
    names = re.findall(r"{(\w+)}", path)
    if not names:
        return None
    last = names[-1]
    if last == "item_id":
        return "review" if "/review/" in path else "plan" if "/plan/" in path else "discovery"
    return "trip" if last == "trip_id" else last


def _open(c, url: str, bad: list) -> None:
    began = time.monotonic()
    try:
        r = c.get(url, follow_redirects=False)
        status, size = r.status_code, len(r.content)
    except Exception as ex:                              # what a server would answer with a 500
        status, size = f"{type(ex).__name__}: {ex}"[:200], 0
    took = time.monotonic() - began
    if not isinstance(status, int) or status >= 500 or took > SECONDS or size > BYTES:
        bad.append((url, status, round(took, 1), size))


def _some(rows: list, most: int, r: random.Random) -> list:
    return rows if len(rows) <= most else r.sample(rows, most)


def _tool(user, name: str, bad: list, **args) -> None:
    token, began = mcp_server._caller_id.set(user.id), time.monotonic()
    try:
        answer = asyncio.run(mcp_server.mcp.call_tool(name, args))
        size = len(repr(answer))
        if time.monotonic() - began > SECONDS or size > BYTES:
            bad.append((name, args, round(time.monotonic() - began, 1), size))
    except Exception as ex:
        bad.append((name, args, f"{type(ex).__name__}: {ex}"[:300]))
    finally:
        mcp_server._caller_id.reset(token)


def test_nothing_an_archive_holds_closes_a_page(env, sent, monkeypatch):
    print(f"seed {SEED}, {ROUNDS} rounds")
    data, rows = _archive(sent, SEED)
    ada, r = _user(), random.Random(SEED)
    c = _web(ada)
    at, page, form = _offer(c, data)
    assert page.count("Can't be brought over") == 0
    form.update({k: "archive" for k in re.findall(r'name="(value-\w+)"', page)}, again="1")
    began = time.monotonic()
    assert c.post(at, data=form).status_code == 303
    doc = import_jobs.state(ada.id)
    assert doc["status"] == "done" and not doc["failed"], doc["failed"]
    assert len(doc["trips"]) >= ROUNDS
    # What is opened below has to be there: every topic, and nearly every type.
    assert doc["did"]["in_trips"]["findings"] > 30 * ROUNDS
    assert doc["did"]["in_trips"]["items"] > len(TRIP_ACTIVITY_TYPES) * ROUNDS * 0.6
    assert sum(d.get("added", 0) for d in doc["did"].values()) > rows / 4
    assert time.monotonic() - began < 30 + rows / 20

    bad: list = []
    ids, most = _ids(ada), 4 + 2 * ROUNDS
    paths = _gets()
    unknown = {p for p in paths if (k := _stands_for(p)) and k not in ids}
    assert not unknown, f"say in _ids what stands there: {unknown}"
    paths |= {"/places/map/data?s=-90&w=-180&n=90&e=180&zoom=3", "/places/map/data?s=0&w=0&n=89&e=90&zoom=20",
              "/places/map/data?q=x", "/places?q=x", "/inbox?bucket=all",
              *(f"/places?lens={k}" for k in ("atlas", "unsorted", "lists", "map"))}
    trip_pages = [p for p in paths if _stands_for(p) == "trip"]
    for path in sorted(paths):
        kind = _stands_for(path)
        every = path in trip_pages or kind == "fid"      # each finding's own page reads other parts
        for values in _some(ids[kind], len(ids[kind]) if every else most, r) if kind else [{}]:
            _open(c, path.format(**values), bad)
    # The same things as an assistant reads them.
    for name in ("list_trips", "dashboard", "list_journal_entries", "list_documents", "list_saved_places",
                 "list_place_lists", "list_review", "get_discovery_profile", "list_activity_types"):
        _tool(ada, name, bad)
    for t in ids["trip"]:
        for name in ("get_trip", "list_expenses", "list_trip_travelers", "list_discovery_places"):
            _tool(ada, name, bad, **t)
    for e in _some(ids["entry_id"], most, r):
        _tool(ada, "get_journal_entry", bad, **e)
    for i in _some(ids["review"], most, r):
        _tool(ada, "get_review_item", bad, **i)
        answer = c.post(f"/review/item/{i['item_id']}/approve", data={"trip_id": ids["trip"][0]["trip_id"]})
        if answer.status_code >= 500:
            bad.append(("approve", i, answer.status_code))
    for t in ids["trip"]:                                # and what approving made
        _open(c, f"/trips/{t['trip_id']}", bad)
    assert not bad, f"seed {SEED}: {len(bad)} of them, first {bad[:12]}"

    # What they take away from here is an archive again.
    again = _export(ada, env)
    path = env / "check.zip"
    path.write_bytes(again)
    plan = archive_rows.check(path, 100 * 1024 * 1024)
    assert len(plan["trips"]) == len(ids["trip"])
    assert not [t["problem"] for t in plan["trips"] if t["problem"]]


def _full(shape):
    """A value with every part that app/archive_shapes.py knows."""
    if isinstance(shape, list):
        return [_full(shape[0])]
    if isinstance(shape, dict):
        inner = getattr(shape, "shape", None)
        return {k: _full(v) for k, v in shape.items()} if inner is None else {
            k: _full(inner) for k in (("NOK",) if isinstance(inner, dict) else ("per_EUR", "per_USD"))}
    return {"number": 2, "bool": True, "code": "NOK", "day": "2031-06-02"}.get(shape, "text")


def _without(value, path=()):
    """`value` with null in one place, and without that place, for every place in it."""
    for key in value if isinstance(value, dict) else range(len(value)):
        for inner in _without(value[key], (*path, key)) if isinstance(value[key], (dict, list)) else ():
            yield {**value, key: inner} if isinstance(value, dict) else [inner]
        if isinstance(value, dict):
            yield {**value, key: None}
            yield {k: v for k, v in value.items() if k != key}
        else:
            yield [None]


def test_null_or_nothing_in_any_known_place_closes_no_page(sent):
    """Each part a page reads from loose JSON, once null and once not there."""
    assert _full(archive_shapes.FINDING)["rates"] == {"NOK": {"per_EUR": 2, "per_USD": 2}}
    ways = [*_without(_full(archive_shapes.FINDING))]
    topics = ("currency", "language", "food", "events", "weather", "safety")

    def edit(d):
        if d["name"] != "Lofoten by ferry":
            return
        first = {**d["discover"]["findings"][0], "items": []}
        d["discover"]["findings"] = [{**first, "topic": t, "place_key": f"NO:{n}", "data": data}
                                     for t in topics for n, data in enumerate(ways)]
        for key, shape in archive_shapes.PLAN.items():
            if key != "context":
                d["packing"]["plan"][key] = [way[0] for way in _without(_full(shape))]

    def entries(d):
        d["entries"] = [{**d["entries"][0], "id": f"null-{n}", "values": v}
                        for n, v in enumerate(_without({"tags": ["text"]}))]
    ada = _user()
    c = _web(ada)
    from test_archive_import import _change, _import
    doc = _import(ada, _change(sent["zip"], edit={"trips/": edit, "journal.json": entries}), c)
    assert doc["status"] == "done" and doc["did"]["in_trips"]["findings"] == len(ways) * len(topics)
    bad: list = []
    with SessionLocal() as s:
        found = [(f.trip_id, f.id, f.topic) for f in s.query(m.DiscoveryFinding).filter_by(user_id=ada.id)]
    trip = found[0][0]
    for url in (f"/trips/{trip}", f"/trips/{trip}/costs", f"/trips/{trip}/packing", "/journal",
                f"/trips/{trip}/finding/{found[0][1]}/calculator"):
        _open(c, url, bad)
    for _, fid, topic in found:
        if topic in ("currency", "language", "food"):      # the three kinds of editor
            _open(c, f"/trips/{trip}/finding/{fid}/edit", bad)
    _tool(ada, "get_trip", bad, trip_id=trip)
    assert not bad, f"{len(bad)} of them, first {bad[:5]}"


def test_a_value_of_another_kind_is_refused_and_never_an_error(env, sent):
    """Any field of any file holding anything at all: the file is refused, or it is
    read and a trip that doesn't fit is named. Nothing else can come out of it."""
    odd, files = Odd(SEED), _files(sent["zip"])
    from test_archive_import_attack import _packed
    path = env / "odd.zip"
    names = [n for n in files if n.endswith(".json")]
    for _ in range(60 * ROUNDS):
        name = odd.r.choice(names)
        doc = json.loads(files[name])
        kind = "manifest" if name == "manifest.json" else "trip" if name.startswith("trips/") \
            else archive_rows._FILES[name]
        where = odd.r.choice([p for p, _ in _parts(doc, schema_of(kind)) if p])
        _put(doc, where, odd.any())
        if name == "manifest.json":
            path.write_bytes(_packed({**files, name: json.dumps(doc).encode()}, manifest=doc))
        else:
            path.write_bytes(_packed({**files, name: json.dumps(doc).encode()}))
        try:
            archive_rows.check(path, 100 * 1024 * 1024)
        except BadArchive:
            pass
        except Exception as ex:
            raise AssertionError(f"seed {SEED}: {name} {where}") from ex


def test_a_file_that_unpacks_to_far_more_is_refused_quickly(sent):
    """300 MB of journal in a small upload, and one that says it is small."""
    from test_archive_import_attack import _packed
    files = _files(sent["zip"])
    files["journal.json"] = b'{"entries": [' + b" " * (40 * 1024 * 1024) + b"]}"
    c = _web(_user())
    for data in (_packed(files), _packed({**files, "README.txt": b"\0" * (300 * 1024 * 1024),
                                          "journal.json": b'{"entries": []}'})):
        assert len(data) < 2 * 1024 * 1024
        began = time.monotonic()
        r = c.post("/account/import", files={"file": ("a.zip", data, "application/zip")})
        assert r.status_code == 400 and time.monotonic() - began < SECONDS
