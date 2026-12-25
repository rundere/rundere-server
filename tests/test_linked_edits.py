"""SPEC-14 §9: a traveller changes a trip on another server from here, the guest's side.
The host is tests/test_linked_trips.py's, taught to take changes. What a real one accepts
is in tests/test_link_edits.py, and the two together in scripts/check_links.py. All data is
invented."""
import copy
import hashlib
import json
import re

import pytest
from fastapi.testclient import TestClient

from test_linked_trip_rules import _tools
from test_linked_trips import (REF, Host, _item, _items, _join, _link, _refresh, _roster, _set,
                               me)   # noqa: F401 - `me` is a fixture

from app import link_client, link_edits, linked_edits, linked_trips, models as m
from app.auth import RateLimiter
from app.config import settings
from app.db import SessionLocal
from app.main import app

EDITS = ("POST", "/link/v1/trip/edits")
TYPED = {"activity_kind": "dining", "name": "Café Example", "when": "2031-05-03T12:30",
         "travelers_shown": "1"}


class Editable(Host):
    def __init__(self):
        super().__init__()
        self.doc |= {"role": "traveller", "editing": True}
        self.doc["trip"] |= {"notes": "Bring boots", "cancel_reason": None}
        self.sent, self.refuse, self.done = [], None, {}
        self.stamp()

    def stamp(self):
        for i in self.doc["timeline"]:
            i.setdefault("proposed", None)
            i["version"] = hashlib.sha256(json.dumps(
                {k: v for k, v in i.items() if k != "version"}, sort_keys=True).encode()
                ).hexdigest()[:32]
        self.etag += 1

    def item(self, ref="one"):
        return next(i for i in self.doc["timeline"] if i["ref"] == ref)

    def edit(self, ref="one", **values):
        """Ana does, on her own server."""
        self.item(ref)["values"].update(values)
        self.stamp()

    def answer(self, h):
        if (h.command, h.path) != EDITS:
            return super().answer(h)
        body = h.body
        link_edits.fits(body)                    # raises on what the real one would refuse
        self.sent.append(body)
        now = {"version": 1, "trip": self.doc}
        tag = {"ETag": f'"{self.etag}"'}
        if self.refuse:
            status, code = self.refuse
            return h.say(status, {"version": 1, "code": code})
        if body["id"] in self.done:
            return h.say(200, {**now, "ref": self.done[body["id"]]}, **tag)
        if body["action"] == "add":
            ref = f"new{len(self.doc['timeline'])}"
            self.doc["timeline"].append(_item(ref, type=body["item"]["type"]))
            self.item(ref)["values"] = {}
        else:
            ref = body["ref"]
            there = [i for i in self.doc["timeline"] if i["ref"] == ref]
            if not there or there[0]["version"] != body["version"]:
                return h.say(409, {**now, "code": "stale" if there else "missing"}, **tag)
        i, item = self.item(ref), body.get("item", {})
        i["values"] = {k: v for k, v in {**i["values"], **item.get("values", {})}.items() if v}
        i |= {k: item[k] for k in ("type", "for", "cancelled") if k in item}
        i["cancel_reason"] = item.get("reason")
        if "proposed" in item:
            i["proposed"] = {"end": None, **item["proposed"], "by": REF["me"], "suggested": False}
        if body["action"] == "lock":
            i["values"]["when"], i["proposed"] = i["proposed"]["start"], None
        if body["action"] == "withdraw":
            i["proposed"] = None
        self.stamp()
        self.done[body["id"]] = ref
        h.say(200, {**now, "ref": ref}, ETag=f'"{self.etag}"')


@pytest.fixture
def host(monkeypatch):
    h = Editable()
    monkeypatch.setattr(settings, "integration_allowed_hosts", h.name)
    yield h
    h.close()


def _path(trip_id, name="Bistro Example"):
    return f"/trips/{trip_id}/activity/{_items(trip_id)[name].id}"


def _form(me, url):   # noqa: F811
    r = me.get(url)
    assert r.status_code == 200, r.text
    return _hidden(r.text)


def _hidden(page):
    return dict(re.findall(r'<input type="hidden" name="(edit_id|version)" value="([^"]*)"', page))


def _text(r):
    return r.text.replace("&#39;", "'").replace("&#34;", '"')


def _copy(trip_id):
    return {n: (a.id, dict(a.values), a.proposed_start, a.cancelled_at is not None)
            for n, a in _items(trip_id).items()}


# ------------------------------------------------------------------ the page
def test_the_page_offers_the_timeline_and_nothing_else(me, host):   # noqa: F811
    trip_id = _join(me, host)
    page = _text(me.get(f"/trips/{trip_id}"))
    path = _path(trip_id)
    assert "+ Add activity" in page and f'{path}/edit"' in page and f'{path}/unlock"' in page
    assert "View only" not in page and "Bring boots" in page
    assert host.item()["version"] in page
    for gone in (f'{path}/delete"', f"/trips/{trip_id}/lock\"", 'data-tab="packing"',
                 'data-tab="costs"', f"/trips/{trip_id}/edit\"", f"/trips/{trip_id}/share"):
        assert gone not in page, gone
    one = me.get(f"/api/v1/trips/{trip_id}").json()
    assert (one["trip"]["my_role"], one["trip"]["can_edit"], one["trip"]["can_edit_items"]) == (
        "traveller", False, True)
    assert not one["captures"] and one["packing"] is None and one["trip_preferences"] is None
    assert me.get("/api/v1/trips").json()[0]["can_edit_items"] is True


def test_a_host_that_takes_no_changes_stays_read_only(me, host):   # noqa: F811
    """An older one, one where they are a viewer, and one that says both."""
    for role, editing in (("traveller", None), ("viewer", True), ("traveller", "yes")):
        host.doc |= {"role": role, "editing": editing}
        host.stamp()
        trip_id = _join(me, host)
        page = _text(me.get(f"/trips/{trip_id}"))
        assert "View only" in page and "+ Add activity" not in page and "Bring boots" not in page
        assert me.post(f"/trips/{trip_id}/activity", **TYPED).status_code == 403
        one = me.get(f"/api/v1/trips/{trip_id}").json()["trip"]
        assert (one["my_role"], one["can_edit_items"]) == ("viewer", False)
        me.post(f"/trips/{trip_id}/leave")
    assert not host.sent


# ------------------------------------------------------------------ the form and the buttons
def test_add_change_cancel_move_and_lock(me, host):   # noqa: F811
    trip_id = _join(me, host)
    form = _form(me, f"/trips/{trip_id}/activity/new")
    r = me.post(f"/trips/{trip_id}/activity", **TYPED, **form, traveler_ids=str(me.traveler))
    assert r.headers.get("hx-redirect", r.headers.get("location")) == f"/trips/{trip_id}", r.text
    assert host.sent[-1] == {"id": form["edit_id"], "action": "add", "item": {
        "type": "dining", "values": {"name": "Café Example", "when": "2031-05-03T12:30"},
        "for": [REF["me"]]}}
    assert _items(trip_id)["Café Example"].values == host.item("new2")["values"]
    assert host.count("GET") == 1                         # the answer was the refresh

    path = _path(trip_id)
    form = _form(me, f"{path}/edit")
    assert form["version"] == host.item()["version"]
    me.post(path, **{**TYPED, "name": "Bistro Example", "notes": "by the\r\nwindow"}, **form)
    assert host.sent[-1]["item"] == {"values": {"when": "2031-05-03T12:30",
                                                "notes": "by the\nwindow"}}
    r = me.post(f"{path}/move", day="2031-05-04", time="10:00", version=host.item()["version"])
    assert r.status_code == 200 and host.sent[-1]["item"] == {
        "proposed": {"start": "2031-05-04T10:00"}}
    assert f"Proposed by {me.name}" in _text(r)
    r = me.post(f"{path}/lock", version=host.item()["version"])
    assert "Locked in." in r.text and r.headers["hx-trigger"] == "rundere:timeline"
    r = me.post(f"{path}/cancel", reason="closed", version=host.item()["version"])
    a = _items(trip_id)["Bistro Example"]
    assert a.cancelled_at and a.cancel_reason == "closed" and a.starts_at == "2031-05-04T10:00"
    # Saved with nothing changed: nobody is asked.
    asked = len(host.sent)
    form = _form(me, f"{path}/edit")
    r = me.post(path, **{**TYPED, "name": "Bistro Example", "when": "2031-05-04T10:00",
                         "notes": "by the\r\nwindow"}, **form)
    assert "save_error" not in r.text and len(host.sent) == asked


def test_only_what_changed_is_sent_and_a_time_the_form_cannot_show_stays(me, host):   # noqa: F811
    host.edit(when="2031-05-02T19:00:30", notes="n" * 20_000, stray="x")
    trip_id = _join(me, host)
    path = _path(trip_id)
    form = _form(me, f"{path}/edit")
    me.post(path, **{**TYPED, "name": "Bistro New", "when": "2031-05-02T19:00",
                     "notes": "n" * 20_000}, **form)
    assert host.sent[-1]["item"]["values"]["name"] == "Bistro New"
    assert not {"notes", "stray"} & host.sent[-1]["item"]["values"].keys()


@pytest.mark.parametrize("why", ["down", "slow", "broken", "later", "lost"])
def test_when_the_host_does_not_answer_what_was_typed_stays(me, host, monkeypatch, why):   # noqa: F811
    trip_id = _join(me, host)
    before = _copy(trip_id)
    form = _form(me, f"/trips/{trip_id}/activity/new")

    def lost(h):
        host.answers.pop(EDITS)
        h.say = lambda *a, **k: h.connection.close()
        host.answer(h)
    if why == "down":
        host.server.shutdown()
        host.server.server_close()
    elif why == "slow":
        monkeypatch.setattr(link_client, "DEADLINE", 1)
        import time
        host.answers[EDITS] = lambda h: time.sleep(3)
    elif why == "broken":
        host.answers[EDITS] = 500
    elif why == "later":                                  # it said when to come back
        host.answers[EDITS] = lambda h: h.say(503, Retry_After="5")
    else:
        host.answers[EDITS] = lost
    r = me.post(f"/trips/{trip_id}/activity", **TYPED, **form)
    if why == "lost":                                     # asked again at once, made once
        assert r.headers.get("hx-redirect") or r.status_code == 303
        assert len(_items(trip_id)) == 3 and len(host.sent) == 2
        assert host.sent[0] == host.sent[1]
        return
    page = _text(r)
    assert "may not have been saved" in page and 'role="alert"' in page, page[:400]
    for kept in ("Café Example", "2031-05-03T12:30", form["edit_id"]):
        assert kept in page
    assert _copy(trip_id) == before and _link(trip_id).claim_until is None
    if why == "down":
        host.server = type("Gone", (), {"shutdown": lambda s: 0, "server_close": lambda s: 0})()
        assert "+ Add activity" in me.get(f"/trips/{trip_id}").text    # it may be back
        return
    # Saving again is the same request.
    host.answers.clear()
    monkeypatch.setattr(link_client, "DEADLINE", 20)
    me.post(f"/trips/{trip_id}/activity", **TYPED, **_hidden(r.text))
    assert host.sent[-1]["id"] == form["edit_id"] and len(_items(trip_id)) == 3


def test_a_change_to_an_older_version_shows_both(me, host):   # noqa: F811
    trip_id = _join(me, host)
    path = _path(trip_id)
    form = _form(me, f"{path}/edit")
    host.edit(address="9 Moved Street", name="Bistro Moved")
    host.item()["for"] = [REF["ana"]]
    host.stamp()
    everyone = [str(p.id) for p in _roster(trip_id).values()]
    r = me.post(path, **{**TYPED, "name": "Bistro Mine"}, **form, traveler_ids=everyone)
    ticked = re.findall(r'name="traveler_ids" value="(\d+)"\s+checked', r.text)
    assert ticked == [str(_roster(trip_id)["Ana Example"].id)]
    page = _text(r)
    assert "changed on" in page and "How it is now" in page
    assert "9 Moved Street" in page and "Bistro Moved" in page and "Bistro Mine" in page
    assert "Bistro Moved" in _items(trip_id)              # the copy caught up
    # What he left alone, Ana's address, is in the form now, so saving again keeps it.
    assert re.search(r'name="address"[^>]*value="9 Moved Street"', r.text), r.text
    again = _hidden(r.text)
    assert again["version"] == host.item()["version"] and again["edit_id"] != form["edit_id"]
    me.post(path, **{**TYPED, "name": "Bistro Mine"}, **again)
    assert host.item()["values"]["name"] == "Bistro Mine"
    # Refreshed here in between: known to be old without asking.
    form = _form(me, f"{path}/edit")
    host.edit(name="Bistro Third")
    _refresh(trip_id)
    asked = len(host.sent)
    r = me.post(f"{path}/lock", version=form["version"])
    assert "in the meantime" in _text(r) and len(host.sent) == asked
    assert "failed" in r.headers["hx-trigger"]


def test_an_item_deleted_there_can_be_added_again(me, host):   # noqa: F811
    trip_id = _join(me, host)
    path = _path(trip_id)
    form = _form(me, f"{path}/edit")
    host.doc["timeline"] = [host.item("two")]
    host.stamp()
    r = me.post(path, **{**TYPED, "name": "Bistro Mine"}, **form)
    assert "add it as a new item" in _text(r) and f'hx-post="/trips/{trip_id}/activity"' in r.text
    me.post(f"/trips/{trip_id}/activity", **{**TYPED, "name": "Bistro Mine"}, **_hidden(r.text))
    assert set(_items(trip_id)) == {"Harbour walk", "Bistro Mine"}


def test_removed_viewer_now_full_and_too_many(me, host):   # noqa: F811
    trip_id = _join(me, host)
    before, path = _copy(trip_id), _path(trip_id)
    form = _form(me, f"/trips/{trip_id}/activity/new")
    for status, code, says in ((422, "full", "takes no more"), (422, "not_now", "as it is now"),
                               (422, "invalid", "didn't accept"), (409, "missing", "isn't on")):
        host.refuse = status, code
        r = me.post(f"/trips/{trip_id}/activity", **TYPED, **form)
        assert says in _text(r) and "Café Example" in r.text
        assert me.post(f"{path}/cancel", reason="too wet").text.count("too wet")
    host.refuse = None
    host.answers[EDITS] = 429
    assert "a lot of changes" in _text(me.post(f"/trips/{trip_id}/activity", **TYPED, **form))
    assert _link(trip_id).state == linked_trips.OK
    host.answers[EDITS] = 404                             # paused: the owner is away
    assert "isn't taking changes" in _text(me.post(f"/trips/{trip_id}/activity", **TYPED, **form))
    assert _copy(trip_id) == before
    host.answers.clear()
    host.refuse = 403, "not_allowed"
    assert "only view" in _text(me.post(f"/trips/{trip_id}/activity", **TYPED, **form))
    assert me.post(f"/trips/{trip_id}/activity", **TYPED, **form).status_code == 403
    _set(trip_id, editing=True)
    host.answers[EDITS] = 410
    r = me.post(f"{path}/lock")
    assert r.headers["hx-redirect"] == "/trips" and me.get(f"/trips/{trip_id}").status_code == 404


def test_leaving_while_a_change_is_on_its_way(me, host):   # noqa: F811
    trip_id = _join(me, host)

    def leave(h):
        host.answers.pop(EDITS)
        me.post(f"/trips/{trip_id}/leave")
        h.say(200, {"version": 1, "ref": "one", "trip": host.doc})
    host.answers[EDITS] = leave
    r = me.ask("post", f"/api/v1/trips/{trip_id}/activities",
               json={"type": "dining", "values": {"name": "x"}})
    assert r.status_code >= 400
    with SessionLocal() as s:
        assert not s.query(m.Trip).filter_by(owner_id=me.id).count()
        assert not s.query(m.TripActivity).filter_by(trip_id=trip_id).count()


def test_a_refresh_under_way_is_waited_for(me, host, monkeypatch):   # noqa: F811
    trip_id = _join(me, host)
    with SessionLocal() as s:
        token = linked_trips._claim(s, _link(trip_id).id)
    monkeypatch.setattr(linked_edits, "CLAIM_WAIT", 0.3)
    r = me.post(f"/trips/{trip_id}/activity", **TYPED)
    assert "being updated" in r.text and not host.sent
    linked_edits._let_go(_link(trip_id).id, token)
    me.post(f"/trips/{trip_id}/activity", **TYPED)
    assert len(host.sent) == 1


def test_one_person_has_two_places_and_a_number_of_changes(me, host, monkeypatch):   # noqa: F811
    trip_id = _join(me, host)
    monkeypatch.setattr(linked_edits, "CLAIM_WAIT", 0.3)
    with linked_trips._turn(me.id), linked_trips._turn(me.id):
        r = me.post(f"/trips/{trip_id}/activity", **TYPED)
        assert "Nothing was changed" in _text(r) and "Café Example" in r.text and not host.sent
    monkeypatch.setattr(linked_trips, "edit_limiter", RateLimiter(1, 600))
    # Joining and "Try again" are counted apart, and so is nothing at all to send.
    monkeypatch.setattr(linked_trips, "ask_limiter", RateLimiter(0, 600))
    monkeypatch.setattr(linked_trips, "refresh_limiter", RateLimiter(0, 600))
    path = f"/api/v1/trips/{trip_id}/activities"
    same = f"{path}/{_items(trip_id)['Bistro Example'].id}"
    for _ in range(3):
        assert me.ask("patch", same, json={}).status_code == 200
    new = {"type": "dining", "values": {"name": "Kiosk"}}
    assert [me.ask("post", path, json=new).status_code for _ in range(2)] == [201, 429]
    assert len(host.sent) == 1 and _link(trip_id).claim is None


# ------------------------------------------------------------------ apps and assistants
def test_the_apps_ordinary_calls(me, host):   # noqa: F811
    trip_id = _join(me, host)
    base = f"/api/v1/trips/{trip_id}/activities"
    r = me.ask("post", base, json={"type": "dining", "values": {"name": "Kiosk"},
                                   "starts_at": "2031-05-03T09:00", "propose": True})
    assert r.status_code == 201, r.text
    new = r.json()
    assert (new["plan_status"], new["proposed_starts_at"], new["proposed_by"]) == (
        "proposed", "2031-05-03T09:00", me.name)
    one = f"{base}/{new['id']}"
    assert me.ask("post", f"{one}/lock").json()["starts_at"] == "2031-05-03T09:00"
    r = me.ask("patch", one, json={"values": {"name": "Kiosk", "when": "2031-05-03T09:30"},
                                   "traveler_ids": [me.traveler]})
    assert r.json()["starts_at"] == "2031-05-03T09:30" and r.json()["traveler_ids"] == [me.traveler]
    r = me.ask("put", f"{one}/proposal", json={"start": "2031-05-04T09:00"})
    assert r.json()["proposed_starts_at"] == "2031-05-04T09:00"
    assert me.ask("delete", f"{one}/proposal").json()["outcome"] == "discarded"
    assert me.ask("patch", one, json={"cancelled": True, "cancel_reason": "shut"}
                  ).json()["cancel_reason"] == "shut"
    sent = len(host.sent)
    for body in ({"values": {"cost": "5"}}, {"values": {"when": "soon"}},
                 {"traveler_ids": [me.traveler + 10_000]}, {"type": "spaceship"}):
        assert me.ask("patch", one, json=body).status_code == 400, body
    assert len(host.sent) == sent
    for method, path, body in (
            ("delete", one, None), ("post", f"/api/v1/trips/{trip_id}/lock", {}),
            ("patch", f"/api/v1/trips/{trip_id}", {"name": "Mine now"}),
            ("post", f"/api/v1/trips/{trip_id}/travelers", {"traveler_id": me.traveler})):
        r = me.ask(method, path, json=body)
        assert r.status_code == 403 and "another server" in r.text, path
    host.answers[EDITS] = 500
    assert me.ask("post", f"{one}/lock").status_code == 503
    # Somebody else, with the same ids.
    for method, path in (("patch", one), ("post", f"{one}/lock")):
        assert me.ask(method, path, me.sam, json={}).status_code == 404


def test_another_sites_page_sends_nothing_to_the_host(me, host):   # noqa: F811
    trip_id = _join(me, host)
    path, evil = _path(trip_id), {"Origin": "https://evil.example"}
    for url in (path, f"/trips/{trip_id}/activity", f"{path}/cancel", f"{path}/lock"):
        assert me.post(url, headers=evil, **TYPED).status_code == 403, url
    assert host.sent == []


def test_an_assistant_proposes(me, host):   # noqa: F811
    trip_id = _join(me, host)
    with TestClient(app) as running:                      # MCP needs the app started
        _an_assistant(me, host, trip_id, _tools(running, type("U", (), {"id": me.id})))


def _an_assistant(me, host, trip_id, rpc):   # noqa: F811
    def call(tool, **args):
        out = rpc("tools/call", {"name": tool, "arguments": {"trip_id": trip_id, **args}})
        return out.get("isError"), json.dumps(out)
    bad, said = call("add_activity", type="dining",
                     values={"name": "Kiosk", "when": "2031-05-03T09:00"})
    assert not bad and "from_another_server" in said
    assert host.sent[-1]["item"] == {"type": "dining", "values": {"name": "Kiosk"},
                                     "proposed": {"start": "2031-05-03T09:00"}}
    one = _items(trip_id)["Bistro Example"].id
    bad, said = call("update_activity", activity_id=one,
                     values={"when": "2031-05-05T10:00", "address": "3 Example Street"})
    assert not bad and host.sent[-1]["item"] == {"values": {"address": "3 Example Street"},
                                                 "proposed": {"start": "2031-05-05T10:00"}}
    for name, args in (("delete_activity", {"activity_id": one}),
                       ("update_trip", {"name": "Mine"})):
        bad, said = call(name, **args)
        assert bad and "another server" in said


# ------------------------------------------------------------------ whose text is looked up
def test_only_what_was_typed_is_looked_up(me, host, monkeypatch):   # noqa: F811
    """D-293: the host's words and links go to no service from here."""
    from app.trips import enrich, geo
    host.edit(mapLink="https://maps.app.goo.gl/theirs", address="1 Their Street")
    trip_id = _join(me, host)
    path, asked = _path(trip_id), []

    def locate(kind, values, **kw):
        asked.append(values)
        return {"points": [geo._point("place", values.get("address") or "x", 1.5, 2.5, "photon")]}
    monkeypatch.setattr(geo, "locate_activity", locate)
    monkeypatch.setattr(enrich, "enrich_activity_values",
                        lambda k, v: asked.append(v) or {**v, "address": "Found Street"})
    theirs = {"mapLink": "https://maps.app.goo.gl/theirs", "address": "1 Their Street"}
    me.post(path, **{**TYPED, **theirs, "name": "Bistro Mine"}, **_form(me, f"{path}/edit"))
    assert asked == [{"name": "Bistro Mine", "when": "2031-05-03T12:30"}]
    asked.clear()
    path = _path(trip_id, "Bistro Mine")
    me.post(path, **{**TYPED, **theirs, "name": "Bistro Mine", "address": "5 My Street"},
            **_form(me, f"{path}/edit"))
    assert asked == [{"address": "5 My Street"}]
    assert host.sent[-1]["item"]["points"] == [
        {"role": "place", "label": "5 My Street", "lat": 1.5, "lon": 2.5, "source": "text"}]


@pytest.mark.parametrize("typed", [{"mapLink": ""}, {"mapLink": "", "address": "5 My Street"},
                                   {"mapLink": "https://maps.app.goo.gl/theirs2"},
                                   {"activity_kind": "tour", "mapLink": ""}])
def test_a_link_left_over_from_the_host_is_not_a_pasted_one(me, host, monkeypatch, typed):   # noqa: F811
    """D-293: clearing the Map field leaves the host's Source, and nobody here pasted that."""
    from app.trips import enrich, geo
    theirs = {"mapLink": "https://maps.app.goo.gl/theirs",
              "sourceLink": "https://maps.app.goo.gl/theirs2"}
    host.edit(**theirs)
    path, asked = _path(_join(me, host)), []
    monkeypatch.setattr(geo, "locate_activity", lambda k, values, **kw: asked.append(values))
    monkeypatch.setattr(enrich, "enrich_activity_values",
                        lambda k, v: pytest.fail("the host's link was opened"))
    me.post(path, **{**TYPED, **theirs, **typed}, **_form(me, f"{path}/edit"))
    assert host.sent and not any("goo.gl" in str(v) for v in asked)


# ------------------------------------------------------------------ what a host may send
def test_hostile_editing_fields(me, host):   # noqa: F811
    one = host.item()
    bad = [{"start": "2031-02-31"}, {"start": "9999-01-01T00:00"}, {"start": ["x"]}, "x", 7,
           {"start": "2031-05-04T10:00:00Z"}, {}]
    for proposed in bad:
        doc = copy.deepcopy(host.doc)
        doc["timeline"][0] |= {"proposed": proposed, "version": ["x"]}
        got = link_client.clean(doc)["timeline"][0]
        assert got["proposed"] is None and "version" not in got, proposed
    one["proposed"] = {"start": "2031-05-04T10:00", "end": "never", "by": "f" * 32,
                       "suggested": "yes", "extra": 1}
    host.doc["trip"]["notes"] = "Boots\x07\u202e\nand maps"
    host.stamp()
    trip_id = _join(me, host)
    a = _items(trip_id)["Bistro Example"]
    assert (a.proposed_start, a.proposed_end, a.proposed_by) == ("2031-05-04T10:00", None, "t:")
    page = _text(me.get(f"/trips/{trip_id}"))
    assert "Suggested" not in page and "\u202e" not in page
    # Its author is one of the trip's people there, never an account or somebody else here.
    assert set(_roster(trip_id)) == {"Ana Example", me.name}


def test_when_editing_is_taken_away_what_came_with_it_goes(me, host):   # noqa: F811
    host.item()["proposed"] = {"start": "2031-05-04T10:00", "end": None, "by": REF["ana"],
                               "suggested": False}
    host.doc["timeline"].append(_item("three", "Maybe"))
    host.item("three")["values"].pop("when")
    host.item("three")["proposed"] = dict(host.item()["proposed"])
    host.stamp()
    trip_id = _join(me, host)
    assert "Proposed by Ana Example" in _text(me.get(f"/trips/{trip_id}"))
    assert _items(trip_id)["Maybe"].starts_at == ""
    host.doc["role"] = "viewer"
    del host.doc["editing"]
    host.doc["timeline"].pop()
    for i in host.doc["timeline"]:
        i.pop("proposed"), i.pop("version")
    host.etag += 1
    _refresh(trip_id)
    assert all(a.proposed_start is None for a in _items(trip_id).values())
    with SessionLocal() as s:
        assert s.get(m.Trip, trip_id).notes is None
    assert "Maybe" not in _items(trip_id) and not _link(trip_id).editing
