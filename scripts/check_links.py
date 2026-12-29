"""Two real servers share a trip (SPEC-14 §11): everything a linked trip goes through,
between two processes with a database each, over HTTP.

    uv run --extra dev python scripts/check_links.py [postgresql+psycopg://user@localhost:5432]

Ana's server (the host) is on SQLite. Ben's (the guest) is on Postgres when a server is
given, in a database called `links_check` that this makes and drops, else on SQLite too.
Never point it at a server that holds real data. Takes under a minute. All data is
invented.

The guest reaches the host at a private address over http, which works only because it is
in TX_INTEGRATION_ALLOWED_HOSTS here, as it would be on a home network.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import sqlalchemy as sa

ROOT = Path(__file__).resolve().parent.parent
# Of three accounts that live for a minute: the one they are made with, and their own.
FIRST, PASSWORD = secrets.token_urlsafe(16), secrets.token_urlsafe(16)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    def __init__(self, name: str, folder: Path, database: str, **env):
        self.port, self.name, self.log = free_port(), name, folder / f"{name}.log"
        self.url = f"http://127.0.0.1:{self.port}"
        # Only what is set here: nothing of the shell's or a .env file's settings.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("TX_")} | {
            "TX_DATABASE_URL": database, "TX_AUTH_REQUIRED": "true",
            "TX_AUTH_COOKIE_SECURE": "false", "TX_JWT_SECRET": secrets.token_hex(32),
            "TX_PUBLIC_BASE_URL": f"https://127.0.0.1:{self.port}",
            "TX_DOCUMENTS_DIR": str(folder / f"{name}-files"), **env}
        self.process = None
        self.chosen: set[str] = set()          # who has a password of their own

    def run(self, *args):
        subprocess.run([sys.executable, *args], cwd=ROOT, env=self.env, check=True,
                       stdout=subprocess.DEVNULL, stderr=self.log.open("a"))

    def setup(self, *people):
        self.run("-m", "alembic", "upgrade", "head")
        for name, *admin in people:
            self.run("-m", "app.cli", "create-user", name, "--password", FIRST, *admin)
            self.run("-m", "app.cli", "set-email", name, f"{name}@example.test")

    def start(self, **env):
        self.env |= env
        self.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(self.port),
             "--log-level", "warning"], cwd=ROOT, env=self.env,
            stdout=self.log.open("a"), stderr=subprocess.STDOUT)
        until = time.monotonic() + 40
        while time.monotonic() < until:
            try:
                if httpx.get(f"{self.url}/health").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            if self.process.poll() is not None:
                break
            time.sleep(0.1)
        raise SystemExit(f"{self.name} didn't start:\n{self.log.read_text()[-3000:]}")

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            self.process.wait(20)
            self.process = None

    def person(self, name: str) -> httpx.Client:
        """Signed in on the web and in the API, as one browser and one app. Whoever made the
        account knows its first password, so the person chooses their own before anything
        opens (SPEC-17 §4.2)."""
        c = httpx.Client(base_url=self.url, timeout=60, follow_redirects=False)
        first = name not in self.chosen
        r = c.post("/login", data={"username": name, "password": FIRST if first else PASSWORD})
        assert r.status_code == 303, f"{name} can't sign in ({r.status_code})"
        if first:
            assert "/second-step/password" in r.headers["location"], r.headers["location"]
            r = c.post("/second-step/password", data={"password": PASSWORD, "confirm": PASSWORD})
            assert r.status_code == 303, f"{name} can't choose a password ({r.status_code})"
            self.chosen.add(name)
        token = ok(c.post("/api/v1/auth/login", json={
            "username": name, "password": PASSWORD})).json()["access"]
        c.headers["Authorization"] = f"Bearer {token}"
        return c


def step(text: str) -> None:
    print(f"  {text}", flush=True)


def ok(r: httpx.Response, *status: int) -> httpx.Response:
    assert r.status_code in (status or (200, 201, 204)), \
        f"{r.request.method} {r.request.url.path}: {r.status_code} {r.headers.get('location', '')} {r.text[:300]}"
    return r


def walk(host: Server, guest: Server) -> None:
    ana, root, ben = host.person("ana"), host.person("root"), guest.person("ben")
    trip = ok(ana.post("/api/v1/trips", json={
        "name": "Lakes Example", "start_date": "2031-05-01", "end_date": "2031-05-09",
    })).json()["id"]
    there = f"/api/v1/trips/{trip}"
    item = ok(ana.post(f"{there}/activities", json={"type": "dining", "values": {
        "name": "Bistro Example", "when": "2031-05-02T19:00"}})).json()["id"]

    def invite(name="Ben") -> str:
        url = ok(ana.post(f"{there}/links", json={"role": "viewer", "name": name})).json()["url"]
        assert url.startswith("https://")
        return url.replace("https://", "http://", 1)     # no certificate on this machine

    def join(url: str) -> str:
        r = ok(ben.post("/trips/join", data={"invitation": url}), 303)
        return r.headers["location"].split("/")[2].split("?")[0]

    def copy(trip_id: str, status: int = 200) -> dict:
        return ok(ben.get(f"/api/v1/trips/{trip_id}"), status).json()

    def refresh(trip_id: str) -> str:
        r = ok(ben.post(f"/trips/{trip_id}/linked/refresh", data={"again": "true"}), 303)
        return r.headers["location"]

    def names(trip_id: str) -> list[str]:
        return sorted(a["title"] for a in copy(trip_id)["activities"])

    step("invite, preview, join")
    url = invite()
    seen = ok(ben.post("/trips/join/preview", data={"invitation": url})).text
    assert "Lakes Example" in seen and host.url.partition("//")[2] in seen
    here = join(url)
    first = copy(here)
    assert first["trip"]["my_role"] == "viewer" and first["trip"]["can_edit"] is False
    assert first["trip"]["hosted_on"] == host.url.partition("//")[2]
    kept = first["activities"][0]["id"]
    links = ok(ana.get(f"{there}/links")).json()["links"]
    assert len(links) == 1, links
    assert join(url) == here, "the same invitation again made another copy"

    step("an edit on the host, and a refresh")
    ok(ana.patch(f"{there}/activities/{item}", json={"values": {
        "name": "Bistro Renamed", "when": "2031-05-03T19:00"}}))
    ok(ana.post(f"{there}/activities", json={"type": "tour", "values": {
        "name": "Boat trip", "when": "2031-05-04T10:00"}}))
    assert refresh(here) == f"/trips/{here}"
    now = copy(here)
    assert len(now["activities"]) == 2 and kept in {a["id"] for a in now["activities"]}
    assert any("Bistro Renamed" in str(a["values"]) for a in now["activities"])
    ok(ana.delete(f"{there}/activities/{item}"))
    refresh(here)
    assert len(names(here)) == 1

    step("nobody changes the copy")
    ok(ben.patch(f"/api/v1/trips/{here}", json={"name": "Mine"}), 403)
    ok(ben.post(f"/trips/{here}/delete"), 403)
    ok(ben.post("/api/v1/journal", json={"body": "Cold water", "trip_id": here}))

    step("the host goes down and comes back")
    host.stop()
    refresh(here)
    assert "answering" in ok(ben.get(f"/trips/{here}")).text and len(names(here)) == 1
    host.start()
    refresh(here)
    assert "answering" not in ok(ben.get(f"/trips/{here}")).text

    step("hosting is turned off and on")
    host.stop()
    host.start(TX_LINKS_HOST="false")
    refresh(here)
    assert "answering" in ok(ben.get(f"/trips/{here}")).text and len(names(here)) == 1
    host.stop()
    host.start(TX_LINKS_HOST="true")
    refresh(here)
    assert "answering" not in ok(ben.get(f"/trips/{here}")).text

    step("the owner is deactivated and comes back")
    del root.headers["Authorization"]        # an admin's pages take a web session only
    ana_id = ok(ana.get("/api/v1/auth/me")).json()["id"]
    ok(root.post(f"/users/{ana_id}/active"), 303)
    refresh(here)
    assert "answering" in ok(ben.get(f"/trips/{here}")).text and len(names(here)) == 1
    ok(root.post(f"/users/{ana_id}/active"), 303)
    ana = host.person("ana")
    refresh(here)
    assert "answering" not in ok(ben.get(f"/trips/{here}")).text

    step("the owner removes the link: the copy goes, the journal stays")
    ok(ana.delete(f"{there}/links/{links[0]['id']}"))
    assert refresh(here) == "/trips"
    copy(here, 404)
    assert "no longer shared" in ok(ben.get("/trips")).text
    entries = ok(ben.get("/api/v1/journal")).json()
    assert [(e["body"], e["trip_id"]) for e in entries] == [("Cold water", None)]

    step("invited again, and leaving")
    here = join(invite("Ben again"))
    ok(ben.post(f"/trips/{here}/leave"), 303)
    copy(here, 404)
    until = time.monotonic() + 15                # the host is told in the background
    while (left := [x for x in ok(ana.get(f"{there}/links")).json()["links"]
                    if not x.get("ended_at")]) and time.monotonic() < until:
        time.sleep(0.2)
    assert not left, left

    step("a traveller changes the trip through the host")
    r = ok(ana.post(f"{there}/links", json={"role": "traveller", "name": "Benji Example"}))
    here = join(r.json()["url"].replace("https://", "http://", 1))
    link, mine = r.json()["link"]["id"], f"/api/v1/trips/{here}/activities"
    assert copy(here)["trip"]["can_edit_items"] is True

    def on_host(name: str) -> dict:
        return next(a for a in ok(ana.get(there)).json()["activities"] if a["title"] == name)

    new = ok(ben.post(mine, json={"type": "dining", "propose": True, "values": {
        "name": "Lakeside Example", "when": "2031-05-05T19:00"}})).json()
    assert on_host("Lakeside Example")["proposed_by"] == "Benji Example"
    ok(ben.post(f"{mine}/{new['id']}/lock"))
    assert on_host("Lakeside Example")["starts_at"] == "2031-05-05T19:00"
    ok(ben.patch(f"{mine}/{new['id']}", json={"cancelled": True, "cancel_reason": "Closed"}))
    assert "Cancelled by Benji Example" in ok(ana.get(f"/trips/{trip}")).text
    ok(ben.patch(f"{mine}/{new['id']}", json={"cancelled": False}))
    ok(ben.delete(f"{mine}/{new['id']}"), 403)

    # Changed on both servers: Ben's form still has what he typed, and shows Ana's.
    typed = {"activity_kind": "dining", "name": "Lakeside by Ben", "when": "2031-05-05T19:00"}

    def form() -> dict:
        page = ok(ben.get(f"/trips/{here}/activity/{new['id']}/edit")).text
        return typed | dict(re.findall(r'name="(edit_id|version)" value="([^"]*)"', page))
    opened = form()
    ok(ana.patch(f"{there}/activities/{on_host('Lakeside Example')['id']}", json={"values": {
        "name": "Lakeside by Ana", "when": "2031-05-05T19:00"}}))
    said = ok(ben.post(f"/trips/{here}/activity/{new['id']}", data=opened)).text
    assert "Lakeside by Ben" in said and "Lakeside by Ana" in said and on_host("Lakeside by Ana")

    # The host is down: nothing changes on either side, and saving the same form works later.
    opened = form()
    host.stop()
    said = ok(ben.post(f"/trips/{here}/activity/{new['id']}", data=opened)).text
    assert "may not have been saved" in said and "Lakeside by Ben" in said
    ok(ben.post(mine, json={"type": "tour", "values": {"name": "Lost"}}), 503)
    assert "Lakeside by Ana" in names(here) and "Lost" not in names(here)
    host.start()
    ok(ben.post(f"/trips/{here}/activity/{new['id']}", data=opened))
    assert on_host("Lakeside by Ben") and "Lakeside by Ben" in names(here)

    step("and reads the costs they are part of")
    roster = ok(ana.post(f"{there}/travelers", json={"name": "Cleo Example"})).json()
    people = {t["display_name"]: t["id"] for t in roster["travelers"]}
    benji, cleo = people["Benji Example"], people["Cleo Example"]

    def spend(title: str, *on: int) -> None:
        ok(ana.post(f"{there}/expenses", json={
            "title": title, "amount": "90", "currency": "EUR", "payer_id": cleo,
            "traveler_ids": list(on)}))
    spend("Rental car", cleo, benji)
    spend("Surprise cake", cleo)
    assert refresh(here) == f"/trips/{here}"
    costs = ok(ben.get(f"/api/v1/trips/{here}/expenses")).json()
    assert [e["title"] for e in costs["expenses"]] == ["Rental car"] and costs["total"] == "90"
    assert {b["net"] for b in costs["balances"]} == {"45", "-45"}, costs["balances"]
    page = ok(ben.get(f"/trips/{here}")).text
    assert "owes 45.00 EUR" in page and "Surprise cake" not in page
    ok(ben.post(f"/api/v1/trips/{here}/expenses", json={
        "title": "Mine", "amount": "1", "currency": "EUR", "payer_id": 1}), 403)

    step("sends a capture there by hand, and nothing else does")
    booking = json.dumps({
        "@context": "https://schema.org", "@type": "LodgingReservation",
        "reservationNumber": "EXAMPLE7", "underName": {"@type": "Person", "name": "Ben"},
        "reservationFor": {"@type": "LodgingBusiness", "name": "Harbour Hotel Example",
                           "address": "3 Example Street, Lisbon, Portugal"},
        "checkinTime": "2031-05-06", "checkoutTime": "2031-05-08"})
    ok(ben.post("/api/v1/capture", json={"title": "Private subject", "html": (
        f'<html><script type="application/ld+json">{booking}</script></html>')}), 202)
    until = time.monotonic() + 30
    while not (queue := ok(ben.get("/api/v1/review?bucket=all")).json()["items"]):
        job = ben.post("/api/v1/review/process")
        assert time.monotonic() < until, f"the capture wasn't read ({job.status_code})"
        time.sleep(0.5)
    capture = queue[0]["id"]
    item = f"/review/item/{capture}"
    assert ok(ben.get(f"/api/v1/review/{capture}")).json()["trip_id"] != here, "picked by itself"
    page = ok(ben.post(f"{item}/assign-trip", data={"trip_id": here})).text
    assert f"What {host.url.partition('//')[2]} will get" in page and "EXAMPLE7" in page
    assert ok(ben.post(f"/api/v1/review/{capture}/approve")).json()["ok"] is False
    ok(ben.post(f"{item}/save", data={"and_approve": "1"}))
    assert "Harbour Hotel Example" not in names(here)
    host.stop()
    said = ok(ben.post(f"{item}/save", data={"and_send": here})).text
    assert "nothing was sent" in said and "send_first" not in said
    host.start()
    for _ in range(2):
        ok(ben.post(f"{item}/save", data={"and_send": here}))
    hotels = [a for a in ok(ana.get(there)).json()["activities"] if a["type"] == "lodging"]
    assert [a["values"]["confirmation"] for a in hotels] == ["EXAMPLE7"], hotels
    assert "Private subject" not in ok(ana.get(there)).text
    assert "Harbour Hotel Example" in names(here)

    step("and packs and researches on their own server")
    sheet = ok(ben.post(f"/trips/{here}/derived-locations/mine", data={"place": "LIS"})).text
    assert "Lisbon, PT" in sheet
    ok(ben.post(f"/api/v1/trips/{here}/packing-items", json={"label": "Boots of Ben"}))
    assert "Boots of Ben" in ok(ben.get(f"/trips/{here}")).text
    assert "Boots of Ben" not in ok(ana.get(f"/trips/{trip}")).text

    ok(ana.delete(f"{there}/links/{link}"))
    ok(ben.post(f"{mine}/{new['id']}/unlock"), 404)
    copy(here, 404)
    ok(ben.get(f"/api/v1/trips/{here}/expenses"), 404)
    assert on_host("Lakeside by Ben")["starts_at"]

    step("the trip is deleted on the host")
    here = join(invite("Ben once more"))
    ok(ana.delete(there))
    assert refresh(here) == "/trips"
    copy(here, 404)
    assert ok(ben.get("/api/v1/trips")).json() == []


def _database(server: str, sql: str) -> None:
    engine = sa.create_engine(f"{server}/postgres", isolation_level="AUTOCOMMIT")
    with engine.connect() as c:
        c.execute(sa.text(sql))
    engine.dispose()


def main() -> None:
    postgres = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else None
    began = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="check-links-") as tmp:
        folder = Path(tmp)
        if postgres:
            _database(postgres, "DROP DATABASE IF EXISTS links_check")
            _database(postgres, "CREATE DATABASE links_check")
        host = Server("host", folder, f"sqlite:///{folder}/host.sqlite3", TX_LINKS_HOST="true")
        guest = Server("guest", folder, f"{postgres}/links_check" if postgres
                       else f"sqlite:///{folder}/guest.sqlite3",
                       TX_LINKS_JOIN="true", TX_SECRETS_KEY=secrets.token_hex(32),
                       TX_INTEGRATION_ALLOWED_HOSTS=f"127.0.0.1:{host.port}")
        try:
            host.setup(("root", "--admin"), ("ana",))
            guest.setup(("ben",))
            host.start()
            guest.start()
            walk(host, guest)
            for server in (host, guest):         # an unhandled error is a failure too
                said = server.log.read_text()
                assert "Traceback" not in said, f"{server.name}:\n{said[-3000:]}"
        except AssertionError:
            for server in (host, guest):
                print(f"--- {server.name}\n{server.log.read_text()[-2000:]}", file=sys.stderr)
            raise
        finally:
            host.stop()
            guest.stop()
            if postgres:
                _database(postgres, "DROP DATABASE IF EXISTS links_check")
    print(f"two servers shared a trip and took it back, in {time.monotonic() - began:.0f} s")


if __name__ == "__main__":
    main()
