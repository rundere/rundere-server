"""Planning runner tests — real DB session, offline geocode, so plan persistence
and the packed-survives-regenerate contract are covered without network.

Since 5.0 a list draws from the person's inventory (SPEC-5 §6.7), so each test
starts with the deployment owner (auth off) having answered a minimal
questionnaire; tests/test_packing_engine_5.py covers the new rules themselves.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from fastapi.testclient import TestClient
    from app.db import SessionLocal, engine
    from app.main import app
    from app.models import (Base, Bag, InventoryItem, PackingItem, PackingPlan,
                            PackingProfile, PackingTemplate, PackingTemplateItem, Trip,
                            TripActivity)
    from planning.runner import answer_questionnaire, generate_plan
    Base.metadata.create_all(engine)
    _client = TestClient(app)
    DEPS = True
except ImportError:
    DEPS = False


def _airports(code):
    t = {"YYZ": ("CA", "Toronto", 43.68, -79.63), "GVA": ("CH", "Geneva", 46.23, 6.11)}
    h = t.get((code or "").upper())
    return None if h is None else SimpleNamespace(
        country=h[0], municipality=h[1], lat=h[2], lon=h[3], icao=None)


class _NoGeo:
    def geocode_place(self, p):
        return None

    def geocode_freeform(self, text):
        return None


# A minimal questionnaire (no bags, so the bag dropdown tests start empty).
ANSWERS = {"style": "neutral", "footwear": "minimal", "clothing": [], "care": [],
           "tech": [], "gear": [], "bags": {}}


def _reset_owner():
    with SessionLocal() as s:
        tpls = [t.id for t in s.query(PackingTemplate).filter(PackingTemplate.user_id.is_(None))]
        s.query(PackingTemplateItem).filter(
            PackingTemplateItem.template_id.in_(tpls)).delete(synchronize_session=False)
        for m in (PackingTemplate, InventoryItem):
            s.query(m).filter(m.user_id.is_(None)).delete(synchronize_session=False)
        s.query(PackingProfile).filter(PackingProfile.traveler_id.is_(None)).delete()
        s.commit()


@pytest.fixture(autouse=True)
def _answered():
    """The owner (auth off) has taken the questionnaire."""
    if not DEPS:
        yield
        return
    _reset_owner()
    with SessionLocal() as s:
        answer_questionnaire(s, user_id=None, traveler_id=None, answers=ANSWERS)
        s.commit()
    yield
    _reset_owner()


def _line(tid, type_key="passport"):
    """The trip's line for one owned catalogue item."""
    with SessionLocal() as s:
        inv = s.query(InventoryItem).filter(InventoryItem.user_id.is_(None),
                                            InventoryItem.type_key == type_key).one()
        return s.query(PackingItem).filter_by(trip_id=tid, inventory_item_id=inv.id).one().id


def _trip():
    with SessionLocal() as s:
        for m in (PackingItem, PackingPlan, TripActivity, Trip):
            s.query(m).delete()
        s.commit()
        t = Trip(name="Alpine trip", start_date="2031-06-02", end_date="2031-06-09")
        s.add(t); s.commit()
        # Dated: an undated item is a proposal, which packing leaves out (D-252).
        s.add(TripActivity(trip_id=t.id, type="flight", starts_at="2031-06-02T09:00",
                           values={"from": "YYZ", "to": "GVA", "when": "2031-06-02T09:00"}))
        s.add(TripActivity(trip_id=t.id, type="lodging",
                           values={"name": "Hotel Lac Bleu", "type": "hotel"}))
        s.commit()
        return t.id


def _gen(tid):
    with SessionLocal() as s:
        return generate_plan(s, s.get(Trip, tid), resolve_airport=_airports,
                             geocoder=_NoGeo()).id


def _template(name="Example ski kit", type_key="cold_ski", item="hoodie"):
    with SessionLocal() as s:
        inv = s.query(InventoryItem).filter(InventoryItem.user_id.is_(None),
                                            InventoryItem.type_key == item).one()
        t = PackingTemplate(user_id=None, type_key=type_key, name=name)
        s.add(t)
        s.flush()
        s.add(PackingTemplateItem(template_id=t.id, inventory_item_id=inv.id, quantity=2))
        s.commit()
        return t.id, inv.id


def _latest(s, tid):
    return (s.query(PackingPlan).filter_by(trip_id=tid)
            .order_by(PackingPlan.generated_at.desc()).first())


def test_picked_templates_persist_and_carry_forward():
    """The person's own pick of templates for a trip replaces 4.x's manual
    archetypes and sticks across a plain re-generate (SPEC-5 §6.7.3)."""
    if not DEPS:
        return
    tid = _trip()
    tpl, hoodie = _template()
    with SessionLocal() as s:
        generate_plan(s, s.get(Trip, tid), resolve_airport=_airports,
                      geocoder=_NoGeo(), manual_archetypes=[tpl, "cold_ski"])
    with SessionLocal() as s:
        plan = _latest(s, tid)
        assert plan.manual_archetypes == [tpl]          # a 4.x archetype id drops out
        assert plan.archetypes == [{"id": tpl, "label": "Example ski kit",
                                    "suggested": False}]
        line = s.query(PackingItem).filter_by(trip_id=tid, inventory_item_id=hoodie).one()
        assert "from your Example ski kit template" in line.reason
        # The template asks for 2, the inventory has 1: capped, and said (§6.7.7).
        assert line.quantity == 1 and f"2 × {line.label} needed, you have 1." in plan.warnings
    with SessionLocal() as s:                            # a plain re-generate keeps it
        generate_plan(s, s.get(Trip, tid), resolve_airport=_airports, geocoder=_NoGeo())
    with SessionLocal() as s:
        assert _latest(s, tid).manual_archetypes == [tpl]
    with SessionLocal() as s:                            # [] goes back to suggestions
        generate_plan(s, s.get(Trip, tid), resolve_airport=_airports,
                      geocoder=_NoGeo(), manual_archetypes=[])
    with SessionLocal() as s:
        plan = _latest(s, tid)
        assert plan.manual_archetypes is None and plan.archetypes == []


def test_template_add_remove_routes(monkeypatch):
    if not DEPS:
        return
    import app.trips.routes as tr
    monkeypatch.setattr(tr, "_airport_resolver", lambda: _airports)
    monkeypatch.setattr(tr, "_photon", lambda: _NoGeo())
    tid = _trip()
    tpl, _ = _template()
    _gen(tid)
    page = _client.get(f"/trips/{tid}").text
    assert f'<option value="{tpl}">Example ski kit</option>' in page
    r = _client.post(f"/trips/{tid}/pack/templates/add", data={"template_id": tpl})
    assert r.status_code == 200 and "from your Example ski kit template" in r.text
    with SessionLocal() as s:
        assert tpl in (_latest(s, tid).manual_archetypes or [])
    r = _client.post(f"/trips/{tid}/pack/templates/add", data={"template_id": "not-mine"})
    with SessionLocal() as s:
        assert _latest(s, tid).manual_archetypes == [tpl]
    r = _client.post(f"/trips/{tid}/pack/templates/remove", data={"template_id": tpl})
    assert r.status_code == 200 and "from your Example ski kit template" not in r.text


def test_generate_persists_a_list_from_the_inventory():
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    with SessionLocal() as s:
        plan = s.query(PackingPlan).filter_by(trip_id=tid).one()
        assert plan.status == "done"
        items = s.query(PackingItem).filter_by(trip_id=tid).all()
        owned = {i.label for i in items if i.inventory_item_id}
        assert "Passport" in owned
        # CH is international vs an empty home set → international essentials in
        assert "Travel insurance" in owned
        assert all(i.item_key.startswith(("inv:", "suggest:")) for i in items)
        # no weather findings → a heads-up warning
        assert any("weather" in w.lower() for w in (plan.warnings or []))


def test_packed_item_survives_regenerate():
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    pid = _line(tid)
    with SessionLocal() as s:
        s.get(PackingItem, pid).status = "packed"
        s.commit()
    _gen(tid)                                        # re-generate
    with SessionLocal() as s:
        assert s.get(PackingItem, pid).status == "packed"   # not reset to draft
    assert _line(tid) == pid                         # upserted, not duplicated


def test_trip_detail_renders_the_packing_plan():
    """Render smoke — catches template traps (e.g. Jinja `grp.items` resolving to
    a dict method) that unit tests on the data alone miss."""
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    r = _client.get(f"/trips/{tid}")
    assert r.status_code == 200
    assert "Packing" in r.text and "yn-pack-row" in r.text


# The packing profile page (5.0 questionnaire): tests/test_packing_settings.py.


def test_check_off_is_inline_not_a_reload():
    """pack returns just the row + an OOB count, with no HX-Redirect — so the page
    doesn't reload / jump (D-85)."""
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    iid = _line(tid)
    r = _client.post(f"/trips/{tid}/pack-item/{iid}/pack")
    assert r.status_code == 200
    assert "HX-Redirect" not in r.headers          # not a full-page navigation
    assert "yn-pack-row" in r.text                 # just the row
    assert 'hx-swap-oob="true"' in r.text          # + the category count
    assert "<html" not in r.text.lower()           # a fragment, not a page
    with SessionLocal() as s:
        assert s.get(PackingItem, iid).status == "packed"


def test_quantity_edit_is_inline_and_survives_regenerate():
    """A line-item edit ("2 pairs of jeans" → 1) is per-trip, not a catalog
    change — it must stick through the next Packing Plan re-generate."""
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    iid = _line(tid)
    r = _client.post(f"/trips/{tid}/pack-item/{iid}/qty", data={"quantity": "3"})
    assert r.status_code == 200
    assert "<html" not in r.text.lower()
    with SessionLocal() as s:
        i = s.get(PackingItem, iid)
        assert i.quantity == 3 and i.edited is True
    _gen(tid)                                       # re-generate
    with SessionLocal() as s:
        i = s.get(PackingItem, iid)
        assert i.quantity == 3                       # not reset by the engine
    assert _line(tid) == iid                         # upserted, not duped


def test_quantity_edit_is_clamped():
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    iid = _line(tid)
    _client.post(f"/trips/{tid}/pack-item/{iid}/qty", data={"quantity": "0"})
    with SessionLocal() as s:
        assert s.get(PackingItem, iid).quantity == 1  # clamped, not 0/negative


def test_bag_edit_accepts_backpack_and_rejects_junk():
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    iid = _line(tid)
    r = _client.post(f"/trips/{tid}/pack-item/{iid}/bag", data={"bag": "backpack"})
    assert r.status_code == 200
    with SessionLocal() as s:
        i = s.get(PackingItem, iid)
        assert i.bag == "backpack" and i.edited is True
    r = _client.post(f"/trips/{tid}/pack-item/{iid}/bag", data={"bag": "duffel"})
    assert r.status_code == 400
    with SessionLocal() as s:
        assert s.get(PackingItem, iid).bag == "backpack"  # rejected, unchanged
    _gen(tid)
    with SessionLocal() as s:
        assert s.get(PackingItem, iid).bag == "backpack"  # survives regenerate


def test_label_edit_renames_the_line_without_touching_the_catalog():
    if not DEPS:
        return
    from planning import catalog
    catalog_label_before = catalog.seed_items()["passport"]["label"]
    tid = _trip()
    _gen(tid)
    iid = _line(tid)
    r = _client.post(f"/trips/{tid}/pack-item/{iid}/label",
                     data={"label": "Passport + photocopy"})
    assert r.status_code == 200
    with SessionLocal() as s:
        assert s.get(PackingItem, iid).label == "Passport + photocopy"
    assert catalog.seed_items()["passport"]["label"] == catalog_label_before  # untouched
    r = _client.post(f"/trips/{tid}/pack-item/{iid}/label", data={"label": "   "})
    assert r.status_code == 400                     # blank rejected


def test_add_custom_item_survives_regenerate_and_can_be_removed():
    """The other half of a line-item edit — swap "Jeans" for "1 pair of jeans +
    1 pair of slacks" by adding a custom line the engine never produced."""
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    r = _client.post(f"/trips/{tid}/pack-item/add",
                     data={"category": "clothing", "label": "Slacks",
                           "quantity": "1", "bag": "carry_on"})
    assert r.status_code == 200
    assert "Slacks" in r.text
    with SessionLocal() as s:
        custom = s.query(PackingItem).filter_by(
            trip_id=tid, label="Slacks", source="custom").one()
        assert custom.edited is True and custom.bag == "carry_on"
        cid = custom.id
    _gen(tid)                                        # re-generate: not pruned
    with SessionLocal() as s:
        assert s.get(PackingItem, cid) is not None
    r = _client.post(f"/trips/{tid}/pack-item/{cid}/remove")
    assert r.status_code == 200
    with SessionLocal() as s:
        assert s.get(PackingItem, cid).status == "removed"


def test_add_custom_item_rejects_bad_category_or_bag():
    if not DEPS:
        return
    tid = _trip()
    _gen(tid)
    r = _client.post(f"/trips/{tid}/pack-item/add",
                     data={"category": "not-a-category", "label": "X",
                           "quantity": "1", "bag": "checked"})
    assert r.status_code == 400
    r = _client.post(f"/trips/{tid}/pack-item/add",
                     data={"category": "clothing", "label": "X",
                           "quantity": "1", "bag": "not-a-bag"})
    assert r.status_code == 400


def _clear_bags():
    with SessionLocal() as s:
        s.query(Bag).delete()
        s.commit()


def test_bag_dropdown_falls_back_to_generic_with_no_inventory():
    """Zero-setup default: no Bag rows yet → the item template's dropdown
    (rendered via the row-returning routes) still offers the generic three."""
    if not DEPS:
        return
    _clear_bags()
    tid = _trip()
    _gen(tid)
    iid = _line(tid)
    r = _client.post(f"/trips/{tid}/pack-item/{iid}/qty", data={"quantity": "1"})
    assert 'value="backpack"' in r.text and 'value="carry_on"' in r.text
    assert 'value="checked"' in r.text


def test_bag_dropdown_lists_real_inventory_once_it_exists():
    """Once the owner has real bags (Packing profile -> Inventory), the per-item
    dropdown should offer THOSE, not the generic categories — the owner's own
    framing: bag tracking is separate from what goes in the bag."""
    if not DEPS:
        return
    _clear_bags()
    try:
        with SessionLocal() as s:
            s.add(Bag(label="Osprey Farpoint 40", kind="backpack", capacity="40L"))
            s.add(Bag(label="Away Carry-On", kind="suitcase", capacity="22in"))
            s.commit()
        tid = _trip()
        _gen(tid)
        iid = _line(tid)
        r = _client.post(f"/trips/{tid}/pack-item/{iid}/qty", data={"quantity": "1"})
        assert "Osprey Farpoint 40" in r.text and "Away Carry-On" in r.text
        assert 'value="backpack"' not in r.text        # generic set replaced

        # assign the real bag; it persists and shows a proper label
        with SessionLocal() as s:
            bag_id = s.query(Bag).filter_by(label="Osprey Farpoint 40").one().id
        r = _client.post(f"/trips/{tid}/pack-item/{iid}/bag", data={"bag": bag_id})
        assert r.status_code == 200
        with SessionLocal() as s:
            i = s.get(PackingItem, iid)
            assert i.bag == bag_id and i.edited is True
        r = _client.post(f"/trips/{tid}/pack-item/{iid}/qty", data={"quantity": "2"})
        assert "Osprey Farpoint 40" in r.text            # label resolved, not the raw id

        # junk / disabled-elsewhere ids are still rejected
        r = _client.post(f"/trips/{tid}/pack-item/{iid}/bag",
                         data={"bag": "not-a-real-bag-id"})
        assert r.status_code == 400
    finally:
        _clear_bags()


def test_bag_label_survives_retiring_a_bag():
    """Retire a bag with `enabled=False` (the admin's documented way to retire
    a catalog/inventory row without orphaning references, same convention as
    PackingCatalogItem) — an item still pointing at it must keep showing its
    real label, not the raw id, even though it's dropped from the dropdown."""
    if not DEPS:
        return
    _clear_bags()
    try:
        with SessionLocal() as s:
            b = Bag(label="Retired Duffel", kind="backpack")
            s.add(b); s.commit()
            bag_id = b.id
        tid = _trip()
        _gen(tid)
        iid = _line(tid)
        _client.post(f"/trips/{tid}/pack-item/{iid}/bag", data={"bag": bag_id})
        with SessionLocal() as s:
            s.query(Bag).filter_by(id=bag_id).update({"enabled": False})
            s.commit()
        r = _client.get(f"/trips/{tid}")
        assert r.status_code == 200
        assert "Retired Duffel" in r.text                # still labeled, not raw id
    finally:
        _clear_bags()


def test_a_line_shared_by_long_named_templates_keeps_its_reason_in_its_column():
    """Template names run to 128 chars and an item can sit in several: the
    reason names them once and never outgrows PackingItem.reason (String(256);
    Postgres raises where SQLite doesn't)."""
    if not DEPS:
        return
    tid = _trip()
    names = [f"Example {c} kit " + "x" * 110 for c in "ABC"]
    ids = [_template(n, type_key="cold_ski")[0] if i == 0 else _template2(n)
           for i, n in enumerate(names)]
    with SessionLocal() as s:
        generate_plan(s, s.get(Trip, tid), resolve_airport=_airports,
                      geocoder=_NoGeo(), manual_archetypes=ids)
    with SessionLocal() as s:
        plan = _latest(s, tid)
        assert plan.status == "done"
        line = s.query(PackingItem).filter(PackingItem.trip_id == tid,
                                           PackingItem.label.ilike("%hoodie%")).one()
        assert len(line.reason) <= 256
        assert line.reason.startswith("from your Example A kit")
        assert line.reason.endswith("…")


def _template2(name, item="hoodie"):
    with SessionLocal() as s:
        inv = s.query(InventoryItem).filter(InventoryItem.user_id.is_(None),
                                            InventoryItem.type_key == item).one()
        t = PackingTemplate(user_id=None, type_key="cold_ski", name=name)
        s.add(t)
        s.flush()
        s.add(PackingTemplateItem(template_id=t.id, inventory_item_id=inv.id, quantity=1))
        s.commit()
        return t.id


def test_templates_are_named_once_in_a_short_reason():
    if not DEPS:
        return
    tid = _trip()
    a, _ = _template("Example ski kit")
    b = _template2("Example hut kit")
    with SessionLocal() as s:
        generate_plan(s, s.get(Trip, tid), resolve_airport=_airports,
                      geocoder=_NoGeo(), manual_archetypes=[a, b])
        line = s.query(PackingItem).filter(PackingItem.trip_id == tid,
                                           PackingItem.label.ilike("%hoodie%")).one()
        assert "from your Example ski kit and Example hut kit templates" in line.reason


def test_a_failed_generate_is_recorded_not_raised(monkeypatch):
    """A flush error mid-generate (Postgres on a bad row) used to leave the
    session needing a rollback, so the closing commit raised: a 500 every time."""
    if not DEPS:
        return
    from planning import runner
    tid = _trip()

    def boom(session, plan, trip_id, pi, user_id=None):
        session.add(PackingItem(trip_id=None, item_key="bad"))   # NOT NULL breach
        session.flush()
    monkeypatch.setattr(runner, "_upsert_item", boom)
    with SessionLocal() as s:
        plan = generate_plan(s, s.get(Trip, tid), resolve_airport=_airports,
                             geocoder=_NoGeo())
        assert plan.status == "failed" and plan.error
    with SessionLocal() as s:
        latest = _latest(s, tid)
        assert latest.status == "failed" and latest.finished_at is not None
        assert s.query(PackingItem).filter_by(trip_id=tid).count() == 0
    monkeypatch.undo()
    with SessionLocal() as s:                       # and the next try just works
        assert generate_plan(s, s.get(Trip, tid), resolve_airport=_airports,
                             geocoder=_NoGeo()).status == "done"
