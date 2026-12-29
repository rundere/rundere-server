"""SPEC-14 §9, D-297: a capture goes to a trip on another server only when the person sends it
there. The host is tests/test_linked_edits.py's. All data is invented."""
import copy
import json
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_capture_ownership import _flight, _hotel, _t
from test_linked_edits import _text, host      # noqa: F401 - `host` is a fixture
from test_linked_trips import _items, _join, _link, client, me      # noqa: F401

from app import integrations, linked_filing, linked_trips, models as m, oauth, retention, scope
from app.committing import commit_item, commit_pending
from app.db import SessionLocal
from app.resolving import resolve_pending

SUBJECT = "Confidential subject"
PRICE = re.compile(r"\b431\b")              # not as part of a port or an id


def _stay(name="Hotel Example", ref="SAME01", status="confirmed"):
    p = _hotel(ref, status)
    p["lodging"] |= {"property_name": name, "check_in": _t("2031-05-03", "date"),
                     "check_out": _t("2031-05-05", "date")}
    p["payment"] = {"total": {"amount": 431.77, "currency": "EUR"}, "paid": None, "due": None,
                    "due_date": None}
    return p


@pytest.fixture
def inbox(me):      # noqa: F811
    """Captures of Ben's, processed as they arrive."""
    made, batches = [], []
    with SessionLocal() as s:
        key = m.ApiKey(client_name=uuid.uuid4().hex, key_hash=uuid.uuid4().hex, user_id=me.id)
        s.add(key)
        s.commit()
        key_id = key.id

    def capture(payload, at=0):
        with SessionLocal() as s:
            batch = m.IngestBatch(api_key_id=key_id, user_id=me.id, status="processed", payload={
                "capture_channel": "email", "subject": SUBJECT, "raw_message_base64": "eA=="})
            s.add(batch)
            s.flush()
            now = datetime.now(timezone.utc) + timedelta(seconds=at)
            item = m.TravelItem(
                item_type=payload["item_type"], schema_version="1.4.0", owner_id=me.id,
                batch_id=batch.id, created_at=now,
                source={"type": "gmail", "ref": uuid.uuid4().hex, "capture_context": {},
                        "received_at": now.isoformat()},
                extraction={"extractor": "llm", "model": "test", "ran_at": now.isoformat(),
                            "confidence": 0.9, "payload": copy.deepcopy(payload)},
                status={"extract": "ok", "resolve": "pending"})
            s.add(item)
            s.commit()
            made.append(item.id)
            batches.append(batch.id)
            resolve_pending(s, item_filter=scope.capture_edit_filter(s.get(m.User, me.id)),
                            clients_for=integrations.ClientCache(s))
            return made[-1]
    yield capture
    with SessionLocal() as s:
        for model, column in ((m.CommitAttempt, m.CommitAttempt.item_id),
                              (m.ItemKey, m.ItemKey.item_id), (m.TravelItem, m.TravelItem.id)):
            s.query(model).filter(column.in_(made)).delete(synchronize_session=False)
        s.query(m.IngestBatch).filter(m.IngestBatch.id.in_(batches)).delete(
            synchronize_session=False)
        s.query(m.ApiKey).filter_by(id=key_id).delete()
        s.commit()


def _get(item_id):
    with SessionLocal() as s:
        return s.get(m.TravelItem, item_id)


def _bucket(item_id):
    from app.review.routes import _bucket_of
    return _bucket_of(_get(item_id))


def _pick(me, item_id, trip_id):      # noqa: F811
    r = me.post(f"/review/item/{item_id}/assign-trip", trip_id=trip_id)
    assert r.status_code == 200, r.text
    return _text(r)


def _send(me, item_id, trip_id, **fields):      # noqa: F811
    r = me.post(f"/review/item/{item_id}/save", and_send=trip_id, **fields)
    assert r.status_code == 200, r.text
    return _text(r)


def test_the_person_picks_sees_what_goes_and_sends(me, host, inbox):      # noqa: F811
    trip_id = _join(me, host)
    item = inbox(_stay())
    # The only trip that covers the dates, and still nobody's guess.
    assert _get(item).trip_id is None and not host.sent
    page = _text(me.get(f"/review/item/{item}"))
    assert f"Lakes Example (on {host.name})" in page and "and_send" not in page

    page = _pick(me, item, trip_id)
    assert _bucket(item) == "ready" and not host.sent
    for said in (f"What {host.name} will get", "Hotel Example", "SAME01", "can't be called back",
                 f"Save &amp; send to {host.name}", "Nothing has been sent yet"):
        assert said in page, said
    assert SUBJECT not in page.split("will get")[1] and not PRICE.search(page.split("will get")[1])
    assert "and_approve" not in page and "Don’t log costs" not in page

    page = _send(me, item, trip_id)
    assert _bucket(item) == "logged"
    sent = host.sent[-1]
    assert sent["action"] == "add" and sent["id"] == f"capture-{item}"
    assert sent["item"]["values"] == {"name": "Hotel Example", "when": "2031-05-03",
                                      "endWhen": "2031-05-05", "confirmation": "SAME01",
                                      "address": "Lisbon, PT"} | {
        "address": sent["item"]["values"]["address"]}
    assert SUBJECT not in json.dumps(host.sent) and not PRICE.search(json.dumps(host.sent))
    there = _items(trip_id)["Hotel Example"]
    assert _get(item).commit["results"][0]["id"] == there.id
    with SessionLocal() as s:
        assert not s.query(m.TripExpense).filter_by(trip_id=trip_id).count()
    # Pressed again, or logged with the rest: it is done.
    _send(me, item, trip_id)
    with SessionLocal() as s:
        commit_item(s, s.get(m.TravelItem, item), None, None, dry_run=False)
    assert len(host.sent) == 1
    assert "change or cancel it on the trip's page" in _text(me.get(f"/review/item/{item}"))


def test_nobody_else_files_it_there(me, host, inbox):      # noqa: F811
    """Matching, the pick at capture, an assistant, a personal token, the apps' approval, the
    batch: none of them sends anything or picks the trip."""
    trip_id = _join(me, host)
    item = inbox(_stay())
    with SessionLocal() as s:
        user = s.get(m.User, me.id)
        token = {"authorization": f"Bearer {oauth.create_pat(s, user, 'assistant')[1]}"}
        row = s.get(m.TravelItem, item)
        row.source = {**row.source, "capture_context": {"trip_id": trip_id}}
        row.status = {**row.status, "resolve": "pending"}
        s.commit()
        resolve_pending(s, item_filter=scope.capture_edit_filter(user),
                        clients_for=integrations.ClientCache(s))
    assert _get(item).trip_id is None
    api = f"/api/v1/review/{item}"
    for headers in (token, me.heads[me.id]["api"]):
        r = client.post(f"{api}/assign-trip", headers=headers, json={"trip_id": trip_id})
        assert r.status_code == 403
    for path, data in ((f"/review/item/{item}/assign-trip", {"trip_id": trip_id}),
                       (f"/review/item/{item}/save", {"and_send": trip_id})):
        r = client.post(path, headers=token, data=data)
        assert _get(item).trip_id is None, path

    # Once the person has picked it, sending it is still theirs.
    _pick(me, item, trip_id)
    for headers in (token, me.heads[me.id]["api"]):
        assert client.post(f"{api}/approve", headers=headers).json()["ok"] is False
        assert client.patch(api, headers=headers, json={"approve": True}).json()["ok"] is False
    assert client.post(f"/review/item/{item}/save", headers=token,
                       data={"and_send": trip_id}).status_code in (401, 403)
    me.post(f"/review/item/{item}/approve")
    me.post(f"/review/item/{item}/save", and_approve="1")
    assert (_get(item).review or {}).get("action_taken") != "approved"
    with SessionLocal() as s:                         # and were it approved all the same
        row = s.get(m.TravelItem, item)
        row.review = {**row.review, "action_taken": "approved"}
        s.commit()
        out = commit_pending(s, dry_run=False, item_filter=m.TravelItem.id == item)
    assert out["writes_failed"] == 1 and out["writes_ok"] == 0
    assert not host.sent and "Hotel Example" not in _items(trip_id)
    # Somebody else's capture, and a trip the page didn't show.
    assert me.post(f"/review/item/{item}/save", me.sam, and_send=trip_id).status_code == 404
    assert "Not sent" in _send(me, item, str(uuid.uuid4())) and not host.sent


def test_a_lost_answer_is_asked_for_again_as_it_was(me, host, inbox, monkeypatch):      # noqa: F811
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    asked = []

    def lost(h):                                      # the host has it, and the line drops
        asked.append(h.body)
        real = h.say
        h.say = lambda *a, **k: h.connection.close()
        host.answer(h)
        h.say = real
    host.answers["POST", "/link/v1/trip/edits"] = lost
    monkeypatch.setattr("app.linked_edits.SOON", -1)
    page = _send(me, item, trip_id)
    assert "may not have been saved" in page and "Not sent" in page
    assert _bucket(item) == "ready" and "Hotel Example" not in _items(trip_id)
    # Rebuilding the Inbox would forget that it was tried.
    with SessionLocal() as s:
        assert linked_filing.batches_tried(s, [item]) == {_get(item).batch_id}

    del host.answers["POST", "/link/v1/trip/edits"]
    from app.trips import geo
    monkeypatch.setattr(geo, "locate_activity", lambda *a, **k: {
        "points": [geo._point("place", "Elsewhere", 3.5, 4.5, "photon")]})
    _send(me, item, trip_id, **{"f:/lodging/property_name": "Hotel Corrected"})
    assert host.sent[1] == asked[0], "not the same request"
    assert [b["action"] for b in host.sent] == ["add", "add", "change"]
    assert set(host.sent[2]["item"]["values"]) == {"name"}
    assert _bucket(item) == "logged"
    assert set(_items(trip_id)) == {"Bistro Example", "Harbour walk", "Hotel Corrected"}


@pytest.mark.parametrize("answer,says", [
    ((422, "full"), "takes no more"), ((403, "not_allowed"), "only view"),
    (404, "isn't taking changes"), (500, "had a problem")])
def test_a_host_that_says_no_leaves_it_in_review(me, host, inbox, answer, says):      # noqa: F811
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    if isinstance(answer, tuple):
        host.refuse = answer
    else:
        host.answers["POST", "/link/v1/trip/edits"] = answer
    assert says in _send(me, item, trip_id)
    row = _get(item)
    assert _bucket(item) == "ready" and not row.commit and row.trip_id == trip_id
    assert "Hotel Example" not in _items(trip_id)


def test_a_later_version_changes_it_and_a_cancellation_cancels_it(me, host, inbox):   # noqa: F811
    trip_id = _join(me, host)
    first = inbox(_stay())
    _pick(me, first, trip_id)
    _send(me, first, trip_id)
    host.edit(host.doc["timeline"][-1]["ref"], notes="Ask for the quiet side")   # Ana, there
    changed = _stay()
    changed["lodging"]["check_out"] = _t("2031-05-06", "date")
    second = inbox(changed, at=60)
    assert _get(second).revision["action"] == "update" and _get(second).trip_id is None
    assert len(host.sent) == 1                        # it waits for them like the first
    linked_trips.refresh(SessionLocal, _link(trip_id).id)
    _pick(me, second, trip_id)
    _send(me, second, trip_id)
    assert host.sent[-1]["action"] == "change"
    assert host.sent[-1]["item"] == {"values": {"endWhen": "2031-05-06"}}
    assert _items(trip_id)["Hotel Example"].values["notes"] == "Ask for the quiet side"

    third = inbox(_stay(status="cancelled"), at=120)
    assert _get(third).revision["action"] == "supersede"
    page = _pick(me, third, trip_id)
    assert "Send the cancellation to" in page and "marked as cancelled" in page
    _send(me, third, trip_id)
    assert host.sent[-1]["item"]["cancelled"] is True and _bucket(third) == "logged"
    assert _items(trip_id)["Hotel Example"].cancelled_at is not None


def test_who_it_is_for(me, host, inbox):      # noqa: F811
    trip_id = _join(me, host)
    from test_linked_trips import REF, _roster
    stay, mine, other = (inbox(_stay()), inbox(_flight(
        "ABC123", "101", "YYZ", "LIS", "2031-05-02T21:00", "2031-05-03T09:30", me.name)),
        inbox(_flight("DEF456", "202", "YYZ", "CDG", "2031-05-04T21:00", "2031-05-05T09:30",
                      "Somebody Unknown")))
    ana = _roster(trip_id)["Ana Example"].id
    for item in (stay, mine, other):
        _pick(me, item, trip_id)
    me.post(f"/review/item/{stay}/save", who_present="1", **{f"who:{ana}": "on"})
    for item in (stay, mine):
        _send(me, item, trip_id)
    assert host.sent[0]["item"]["for"] == [REF["ana"]]
    assert host.sent[1]["item"]["for"] == [REF["me"]]


def test_when_the_copy_goes_the_capture_stays(me, host, inbox):      # noqa: F811
    trip_id = _join(me, host)
    sent, picked = inbox(_stay()), inbox(_stay("Other Hotel", "OTHER9"))
    for item in (sent, picked):
        _pick(me, item, trip_id)
    _send(me, sent, trip_id)
    # The host sets its trip's dates, not how long a capture is kept here.
    host.change(start_date="2001-01-01", end_date="2001-01-02")
    linked_trips.refresh(SessionLocal, _link(trip_id).id)
    with SessionLocal() as s:
        rows = [s.get(m.TravelItem, sent)]
        batch = SimpleNamespace(received_at=datetime(2030, 1, 1, tzinfo=timezone.utc))
        assert retention._batch_keep_until(s, batch, rows).isoformat() == "2032-05-05"
    me.post(f"/trips/{trip_id}/leave")
    assert _get(sent).trip_id is None and _get(picked).trip_id is None
    assert _bucket(sent) == "logged" and _bucket(picked) != "logged"
    assert _get(sent).batch_id and len(host.sent) == 1


def test_a_trip_that_takes_no_changes_is_not_offered(me, host, inbox):      # noqa: F811
    host.doc["role"] = "viewer"
    trip_id = _join(me, host)
    item = inbox(_stay())
    page = _text(me.get(f"/review/item/{item}"))
    assert "takes no changes from you" in page and f'value="{trip_id}"' not in page
    assert me.post(f"/review/item/{item}/assign-trip", trip_id=trip_id).status_code == 403


def _strict(host, monkeypatch, *, lose=0):      # noqa: F811
    """As app/link_edits.py has it: an id is for one request, letter for letter. The first
    `lose` answers get lost, after the host did what was asked."""
    bodies, left = {}, [lose]
    lock = threading.Lock()

    def answer(h):
        with lock:
            if bodies.setdefault(h.body["id"], h.body) != h.body:
                return h.say(409, {"version": 1, "code": "reused", "trip": host.doc},
                             ETag=f'"{host.etag}"')
            if not left[0]:
                return host.answer(h)
            left[0] -= 1
            real, h.say = h.say, lambda *a, **k: h.connection.close()
            host.answer(h)
            h.say = real
    host.answers["POST", "/link/v1/trip/edits"] = answer
    monkeypatch.setattr("app.linked_edits.SOON", -1)
    # The geocoder never finds quite the same place twice.
    from app.trips import geo
    found = iter(range(1, 90))
    monkeypatch.setattr(geo, "locate_activity", lambda *a, **k: {
        "points": [geo._point("place", "Somewhere", float(next(found)), 4.5, "photon")]})


def _hotels(host):      # noqa: F811
    return [i for i in host.doc["timeline"] if i["type"] == "lodging"]


def test_two_tabs_at_once(me, host, inbox, monkeypatch):      # noqa: F811
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    _strict(host, monkeypatch)
    pages, start = [], threading.Barrier(3)

    def tab():
        start.wait()
        pages.append(_send(me, item, trip_id))
    tabs = [threading.Thread(target=tab) for _ in range(3)]
    [t.start() for t in tabs]
    [t.join() for t in tabs]
    assert len(pages) == 3 and len(_hotels(host)) == 1 and _bucket(item) == "logged"
    assert len([n for n in _items(trip_id) if n == "Hotel Example"]) == 1


def test_answers_lost_in_two_tabs(me, host, inbox, monkeypatch):      # noqa: F811
    """Two open attempts that differ, of which the host has the first."""
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    _strict(host, monkeypatch, lose=1)
    assert "may not have been saved" in _send(me, item, trip_id)
    with SessionLocal() as s:                         # the second tab's, never answered
        first = s.query(m.CommitAttempt).filter_by(item_id=item).one()
        other = copy.deepcopy(first.request_payload)
        other["body"]["item"]["values"]["name"] = "Hotel Other Tab"
        s.add(m.CommitAttempt(item_id=item, target=first.target, operation="add",
                              request_payload=other))
        s.commit()
    _send(me, item, trip_id)
    assert _bucket(item) == "logged" and len(_hotels(host)) == 1


def test_a_refusal_halfway_goes_on_where_it_stopped(me, host, inbox, monkeypatch):  # noqa: F811
    """The lost request is confirmed, and the correction after it is refused."""
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    _strict(host, monkeypatch, lose=1)
    _send(me, item, trip_id)
    strict = host.answers["POST", "/link/v1/trip/edits"]
    host.answers["POST", "/link/v1/trip/edits"] = lambda h: (
        strict(h) if h.body["action"] == "add" else h.say(422, {"version": 1, "code": "full"}))
    page = _send(me, item, trip_id, **{"f:/lodging/property_name": "Hotel Corrected"})
    assert "takes no more" in page and _bucket(item) == "ready" and not _get(item).commit
    host.answers["POST", "/link/v1/trip/edits"] = strict
    _send(me, item, trip_id)
    assert [h["values"]["name"] for h in _hotels(host)] == ["Hotel Corrected"]
    assert _bucket(item) == "logged"


def test_a_newer_capture_after_a_lost_answer(me, host, inbox, monkeypatch):      # noqa: F811
    trip_id = _join(me, host)
    first = inbox(_stay())
    _pick(me, first, trip_id)
    _strict(host, monkeypatch, lose=1)
    _send(me, first, trip_id)
    changed = _stay()
    changed["lodging"]["check_out"] = _t("2031-05-06", "date")
    second = inbox(changed, at=60)
    _pick(me, second, trip_id)
    _send(me, second, trip_id)
    assert [h["values"]["endWhen"] for h in _hotels(host)] == ["2031-05-06"]


def test_the_link_ends_between_the_choice_and_the_click(me, host, inbox):      # noqa: F811
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    host.answers["POST", "/link/v1/trip/edits"] = 410
    page = _send(me, item, trip_id)
    assert "no longer shared with you" in page and _link(trip_id) is None
    row = _get(item)
    assert row.trip_id is None and not row.commit and _bucket(item) != "logged"
    # The same click once more, from the page that was open.
    assert "isn't for that trip any more" in _send(me, item, trip_id) and not host.sent


def test_made_a_viewer_or_left_between_the_choice_and_the_click(me, host, inbox):  # noqa: F811
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    host.doc["role"] = "viewer"
    host.etag += 1
    linked_trips.refresh(SessionLocal, _link(trip_id).id)
    page = _text(me.get(f"/review/item/{item}"))
    assert "takes no changes from you right now" in page
    assert "Not sent" in _send(me, item, trip_id) and not host.sent
    me.post(f"/trips/{trip_id}/leave")
    assert "Not sent" in _send(me, item, trip_id) and _get(item).trip_id is None


def test_joining_again_says_that_it_was_sent_before(me, host, inbox):      # noqa: F811
    trip_id = _join(me, host)
    item = inbox(_stay())
    _pick(me, item, trip_id)
    assert "sent before" not in _text(me.get(f"/review/item/{item}"))
    with SessionLocal() as s:                         # an answer that never came
        s.add(m.CommitAttempt(item_id=item, target=linked_filing.TARGET, operation="add",
                              request_payload={"trip_id": trip_id, "link_id": "an earlier one",
                                               "body": {}}))
        s.commit()
    assert "sent before" in _text(me.get(f"/review/item/{item}"))


def test_the_hosts_words_stay_out_of_what_a_send_looks_up(me, host, inbox, monkeypatch):  # noqa: F811
    """An update is laid over what others wrote on the item there, links included."""
    from app.trips import enrich, geo
    trip_id = _join(me, host)
    first = inbox(_stay())
    _pick(me, first, trip_id)
    _send(me, first, trip_id)
    host.edit(host.doc["timeline"][-1]["ref"], notes="Zebrafish",
              address="1 Zebrafish Street", mapLink="https://maps.app.goo.gl/zebrafish")
    linked_trips.refresh(SessionLocal, _link(trip_id).id)
    asked = []
    monkeypatch.setattr(geo, "locate_activity", lambda *a, **k: asked.append(a))
    monkeypatch.setattr(enrich, "enrich_activity_values", lambda *a: asked.append(a) or a[1])
    changed = _stay("Hotel Renamed")
    second = inbox(changed, at=60)
    _pick(me, second, trip_id)
    _send(me, second, trip_id)
    assert _bucket(second) == "logged" and asked
    assert "ebrafish" not in json.dumps(asked)
